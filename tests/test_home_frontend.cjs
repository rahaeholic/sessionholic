const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 첫 화면(web/home.js)을 작은 가짜 DOM에서 돌린다. 카드와 서버 호출은 시험이 준다.
const NOW = 1800000000;
class Node {
  constructor(tag = 'div') { Object.assign(this, { tag, children: [], parent: null, dataset: {}, listeners: {}, attrs: {}, style: {}, className: '', hidden: false, own: '', value: '', disabled: false, scrollTop: 0 }); }
  set textContent(value) { this.own = String(value); this.children = []; }
  get textContent() { return this.own + this.children.map((node) => node.textContent).join(' ').replace(/ +/g, ' '); }
  get isConnected() { return this.root || !!this.parent?.isConnected; }
  append(...nodes) { for (let node of nodes) { if (typeof node === 'string') node = Object.assign(new Node('#text'), { own: node }); node.parent?.children.splice(node.parent.children.indexOf(node), 1); node.parent = this; this.children.push(node); } }
  replaceChildren(...nodes) { for (const node of this.children) node.parent = null; this.children = []; this.append(...nodes); }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  click() { return this.listeners.click?.({}); }
  focus() { this.focused = true; }
  contains(node) { for (; node; node = node.parent) if (node === this) return true; return false; }
  all() { return this.children.flatMap((node) => [node, ...node.all()]); }
  querySelector(selector) { return this.all().find((node) => selector === 'button' ? node.tag === 'button' : node.className.split(' ').includes(selector.slice(1))) || null; }
}
const session = (id, phase, extra = {}) => ({ key: id, id, host: 'desk', agent: 'claude', title: id, phase, updatedAt: NOW - 60, account: 'kim', origin: 'human', ...extra });

function home({ sessions = [], windows = [], accounts, phone = false, post, search, embedded = false } = {}) {
  const ids = {}, calls = [], doc = new Node(); doc.root = true;
  const $ = (id) => ids[id] ||= (() => { const node = new Node(); doc.append(node); return node; })();
  const el = (tag, className, text) => { const node = new Node(tag); if (className) node.className = className; if (text != null) node.textContent = text; return node; };
  const state = { authenticated: true, search: '', filters: {}, chats: new Map(), terminals: [], phaseFilter: '', showOld: false, showRemoved: false, historySearch: {}, selected: null,
    usage: accounts && { accounts }, snapshot: { serverTime: NOW, retainedDisplayVersion: 'v1', hosts: [{ name: 'desk', label: '책상', ok: true, fetchedAt: NOW }] } };
  let ready;
  const timers = [];
  const context = { console, setTimeout: (fn) => (timers.push(fn), timers.length), clearTimeout: (id) => { timers[id - 1] = null; }, setInterval() {}, encodeURIComponent,
    document: { hidden: false, activeElement: null }, $, el, state, AGENTS: {}, FINISHED_SECONDS: 10800, BOT_STATUS: {}, INSTANCE: { shortName: '보드', historyKey: 'x' },
    window: { addEventListener: (name, fn) => { if (name === 'DOMContentLoaded') ready = fn; }, requestAnimationFrame: (fn) => fn(), SessionholicWorkspace: embedded ? { embedded: true } : undefined },
    button: (text, className, action) => { const node = el('button', className, text); if (action) node.addEventListener('click', action); return node; },
    setText: (node, value) => { if (node.textContent !== String(value)) node.textContent = value; },
    setClass: (node, name, on) => { const names = node.className.split(' ').filter((item) => item && item !== name); if (on) names.push(name); node.className = names.join(' '); },
    placeChildren: (node, nodes) => node.replaceChildren(...nodes), allSessions: () => sessions,
    groupOf: (s) => ({ ask: 'needs_input', run: 'working' })[s.phase] || (NOW - s.updatedAt < 10800 ? 'finished' : 'rest'),
    sessionRemoved: (s) => !!s.removed, sessionPinned: (s) => !!s.pinned, sessionUnread: () => false, titleOrder: (a, b) => a.title.localeCompare(b.title),
    sessionCategoryOf: (s) => s.category || 'general', originOf: (s) => s.origin, botNameOf: (s) => s.bot, sourceOf: (s) => ({ id: s.id }), chatKey: (s) => s.id,
    card: (s) => { const row = el('div', 'card-row'); row.card = el('button', 'card'); row.card.append(el('span', 'card-title', s.title)); row.dataset.sessionKey = s.key; row.dataset.sourceKey = s.id; row.append(row.card); return row; },
    accountMark: () => el('span', 'account-mark'), sessionAccountMark: (s) => ({ text: `Claude ${s.account}`, known: true, agent: 'claude' }), writeAccountMark: (node, mark) => { node.textContent = mark.text; },
    updateCard() {}, cardBadge: () => ['열림'], cardLine: (text) => String(text || '').trim(), kstDayName: () => '오늘', kstDate: () => ({ time: '09:00', week: '일' }), ago: () => '방금',
    usageAccountState: (a) => a.apiCredit ? [a.note || '구독 혜택', ''] : ({ runout: ['내일 소진 예상', 'red'], ok: ['여유', 'green'], gain: ['먼저 쓰기', 'accent'] })[a.state] || ['못 읽음', ''], usageFirst: (a) => a.useFirst || null, openUsage: () => calls.push('usage'),
    usageDeadlines: (data) => data?.deadlines || [], USAGE_CREDIT_STATUS: { login_required: '로그인 필요' }, usageMoney: (value) => `US$${value}`, usageCreditLimit: (limit) => limit && { left: limit.limit - limit.used, passed: false, at: 1 },
    usageUntil: (at, word) => el('span', 'usage-until', `${word}까지 5시간 남음`), usageDeadlineAction: (item) => `지금 ${item.name} 쓰기`,
    phoneLayout: () => phone, selectedSession: () => undefined, networkOffline: () => false, sheet: (id) => ({ open: () => { $(id).open = true; } }), closeSheet: (id) => { $(id).open = false; },
    openTerminal: (row) => calls.push(['terminal', row.id]), refreshTerminals: async () => {}, toast: (text) => calls.push(['toast', text]), openSettings() {},
    retainedPath: (after) => `/${after}${after.startsWith('q::') ? '' : '&after='}`,
    matches: (s) => s.title.includes(state.search), renderCounts() {}, renderFilters() {}, renderRecoveries() {}, resetFilters: () => context.window.SessionholicHome.render(sessions, NOW),
    renderGroups: (shown) => { calls.push(['found', shown.map((s) => s.id)]); $('groups').replaceChildren(); },
    api: async (url, options = {}) => {
      if (options.method === 'POST' && url === '/api/waiting-windows') { calls.push(options.body); return post(options.body); }
      if (url === '/api/chat/state') return { prompt: { question: '배포할까요?' } };
      if (url.startsWith('/q:')) { calls.push(url); return search?.(url) || { sessions: [] }; }
      return { windows };
    } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/home.js'), 'utf8'), context);
  ready();
  const board = context.window.SessionholicHome, draw = () => board.render(sessions, NOW);
  const section = (key) => $('groups').children.find((node) => node.dataset.homeSection === key);
  return { $, state, calls, board, draw, section, sessions, timers, context, text: (key) => section(key)?.textContent || '', named: (root, label) => root.all().find((node) => node.tag === 'button' && node.textContent === label) };
}
const settle = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve(); };
const trust = (id, extra = {}) => ({ id, kind: 'trust', folder: `/w/${id}`, repository: '/srv/shop', fingerprint: `f${id}`, bot: '기디언', board: false, agent: 'claude', warnings: [], ...extra });

test('다른 계정의 세션이 이어받은 일은 줄에 한마디로 보인다', async () => {
  const h = home({ sessions: [session('막힌 일', 'run', { handedTo: { source: { id: 'n' }, at: 1 } }), session('보통 일', 'run')] });
  h.draw(); await settle();
  assert.equal(h.text('run').match(/다른 계정에서 이어서 하는 중/g).length, 1);
});

test('첫 화면은 답할 것, 돌고 있는 것, 고정, 최근 끝난 것 순서이고 최근 것은 접혀 있다', async () => {
  const h = home({ sessions: [session('끝', 'idle'), session('고정', 'idle', { pinned: true, updatedAt: 1 }), session('일', 'run', { openedBy: '듀엣' }), session('물음', 'ask'), session('옛것', 'idle', { updatedAt: 1 }), session('지움', 'run', { removed: true })] });
  h.draw(); await settle();
  assert.deepEqual(h.$('groups').children.map((node) => node.dataset.homeSection), ['ask', 'run', 'pinned', 'recent']);
  assert.match(h.text('ask'), /물음.*배포할까요\?/);
  assert.match(h.text('run'), /일 .*Claude kim 듀엣 작업/);
  assert.doesNotMatch(h.$('groups').textContent, /옛것|지움/);
  assert.match(h.text('recent'), /최근 끝난 것 1개/);
  assert.equal(h.section('recent').querySelector('.card'), null, 'a closed fold holds no card for the arrow keys');
  h.section('recent').querySelector('button').click();
  assert.ok(h.section('recent').querySelector('.card'));
});

test('봇 작업은 답이 필요할 때만 보이고, 도는 것은 한 줄로 접힌다', async () => {
  const bot = { category: 'gideon', origin: 'agent' };
  const h = home({ sessions: [session('봇일', 'run', bot), session('봇일2', 'run', { category: 'bot', bot: '도우미' }), session('봇끝', 'idle', bot), session('봇물음', 'ask', bot)] });
  h.draw(); await settle();
  assert.match(h.text('ask'), /봇물음.*기디언 작업/);
  assert.match(h.text('run'), /봇 작업 2개/);
  assert.doesNotMatch(h.$('groups').textContent, /봇일|봇끝/);
  h.named(h.section('run'), '봇 작업 2개 ')?.click();
  assert.match(h.text('run'), /봇일/);
});

test('답할 것이 없으면 그렇다고 말한다', () => {
  const h = home({ sessions: [session('끝', 'idle')] }); h.draw();
  assert.match(h.text('ask'), /답할 것 0 지금 답할 것이 없어요\./);
});

test('멈춘 창은 같은 물음끼리 한 줄이고, 이미 목록에 있는 세션은 겹치지 않는다', async () => {
  const h = home({ sessions: [session('물음', 'ask', { sessionId: 's1' })], windows: [trust('a'), trust('b'), { id: 'c', kind: 'permission', fingerprint: 'p', board: true, agent: 'claude' }, trust('d', { bot: null, session: 's1' })] });
  h.draw(); await settle();
  assert.equal(h.section('ask').count.textContent, '3');
  assert.match(h.text('ask'), /기디언 창 2개/);
  assert.match(h.text('ask'), /이름 없는 클로드 창 권한을 허용할지/);
  h.state.terminals = [{ id: 'c' }];
  h.named(h.section('ask'), '열어서 답하기').click(); await settle();
  assert.deepEqual(h.calls.at(-1), ['terminal', 'c']);
});

test('모두 믿기는 창과 폴더를 보여 준 뒤, 누르면 하나씩 보낸다', async () => {
  let open = 0, most = 0;
  const h = home({ sessions: [session('일', 'run')], windows: [trust('a'), trust('b')], post: async () => { most = Math.max(most, open += 1); await null; open -= 1; return { status: 'trusted' }; } });
  h.draw(); await settle();
  h.named(h.section('ask'), '2개 모두 믿기').click();
  assert.equal(h.calls.length, 0, 'opening the sheet sends nothing');
  assert.match(h.$('windows-list').textContent, /\/w\/a.*\/w\/b/);
  h.$('windows-all').click(); h.$('windows-all').click(); await settle(); await settle();
  assert.deepEqual(h.calls.map((call) => [call.action, call.id, call.folder, call.fingerprint]), [['trust', 'a', '/w/a', 'fa'], ['trust', 'b', '/w/b', 'fb']]);
  assert.equal(most, 1);
  assert.match(h.$('windows-status').textContent, /2개 중 2개/);
});

test('바뀐 창은 건너뛰고, 결과를 모르면 거기서 멈춘다', async () => {
  const answers = { a: () => { throw Object.assign(new Error('물음이 바뀌었어요.'), { code: 'window_changed' }); }, b: () => ({ status: 'unconfirmed' }), c: () => ({ status: 'trusted' }) };
  const h = home({ sessions: [session('일', 'run')], windows: ['a', 'b', 'c'].map((id) => trust(id)), post: async ({ id }) => answers[id]() });
  h.draw(); await settle();
  h.board.openWindows(h.board.ui.windows, 'trust'); h.$('windows-all').click(); await settle(); await settle();
  assert.deepEqual(h.calls.map((call) => call.id), ['a', 'b']);
  assert.match(h.$('windows-status').textContent, /3개 중 0개/);
});

test('남은 사용량은 계정마다 한 줄이고 누르면 사용량 화면이 열린다', () => {
  const accounts = [{ name: '가', kind: 'claude', state: 'runout', weekly: { remaining: 21, resetsAt: new Date(Date.now() + 9e8).toISOString() }, scoped: [{ label: '페이블', remaining: 2 }], parts: { duet: 22 } },
    { name: '나', kind: 'api' }];
  for (const phone of [false, true]) {
    const h = home({ sessions: [session('일', 'run')], accounts, phone }); h.draw();
    const usage = phone ? h.$('groups').children.at(-1) : h.$('detail').children[0];
    assert.equal(usage.id, 'home-usage', phone ? 'under the list' : 'in the conversation place');
    assert.match(usage.textContent, /가 .*21% 내일 소진 예상 · 페이블 몫 2% 남음 · 듀엣이 22% 씀/);
    assert.match(usage.textContent, /나는 잔액을 읽지 못해요/);
    usage.querySelector('button').click();
    assert.deepEqual(h.calls, ['usage']);
  }
});

test('API는 월 무료 잔액과 로그인 상태를 구분한다', () => {
  const line = (apiCredit, note) => {
    const h = home({ accounts: [{ name: 'API', kind: 'api', apiCredit, note }] });
    h.draw();
    return h.$('detail').textContent;
  };
  assert.match(line({ status: 'ready', left_usd: 8.25 }), /무료 US\$8\.25 남음/);
  assert.match(line({ status: 'login_required' }, '로그인 필요'), /로그인 필요/);
});

test('듀엣 크레딧은 그 계정 줄에 남은 금액과, 24시간 한도를 다 썼으면 언제까지 못 쓰는지 적는다', () => {
  const line = (freeCredit) => { const h = home({ accounts: [{ name: '가', kind: 'claude', state: 'ok', weekly: { remaining: 80 }, freeCredit }] }); h.draw(); return h.$('detail').textContent; };
  const week = { used: 150, limit: 500 };
  assert.match(line({ status: 'ready', week, day: { used: 75, limit: 75 } }), /듀엣 크레딧 US\$350 남음 · 크레딧 24시간 한도 다 씀 ?, 초기화까지 5시간 남음/);
  assert.match(line({ status: 'ready', week, day: { used: 5, limit: 75 }, old: true }), /듀엣 크레딧 US\$350 남음 · 오래된 값/);
  assert.match(line({ status: 'login_required', week: null }), /듀엣 크레딧 로그인 필요/);
  assert.doesNotMatch(line({ status: 'ready', week, otherAccount: true }), /듀엣 크레딧/);
  assert.doesNotMatch(line(undefined), /듀엣 크레딧/);
});

test('기한이 급한 것은 그 계정 줄에도 짧게 나온다', () => {
  const h = home({ accounts: [{ id: 'a', name: '가', kind: 'claude', state: 'ok', weekly: { remaining: 3 } }, { id: 'b', name: '나', kind: 'claude', state: 'ok', weekly: { remaining: 60 } }] });
  h.state.usage.deadlines = [{ account: 'a', alert: 'now', name: '쿠폰', until: '2026-12-25T16:59:00+09:00' }, { account: 'b', alert: null, name: '먼 쿠폰', until: '2026-12-25T16:59:00+09:00' }];
  h.draw();
  assert.match(h.$('detail').textContent, /지금 쿠폰 쓰기, 만료까지 5시간 남음/);
  assert.doesNotMatch(h.$('detail').textContent, /먼 쿠폰/);
});

test('먼저 쓸 계정 줄에는 초기화권 기한이 한 번만 나온다', () => {
  const first = { id: 'a', name: '가', kind: 'claude', state: 'gain', weekly: { remaining: 80 }, useFirst: { name: '쿠폰', until: 1 } };
  const line = (deadlines) => { const h = home({ accounts: [first] }); h.state.usage.deadlines = deadlines; h.draw(); return h.$('detail').textContent; };
  assert.match(line([]), /먼저 쓰기 · 쿠폰 만료까지 5시간 남음/);
  assert.equal(line([{ account: 'a', alert: 'remind', name: '쿠폰', until: '2026-12-25T16:59:00+09:00' }]).match(/쿠폰/g).length, 1);
});

test('작업을 열면 사용량이 목록 아래로 가고, 처음 읽은 사용량은 바로 나타난다', () => {
  const h = home({ sessions: [session('일', 'run')] }); h.draw();
  assert.equal(h.$('detail').children.length, 0);
  h.state.usage = { accounts: [{ name: '가', kind: 'claude', state: 'ok', weekly: { remaining: 80 } }] };
  h.board.usageRead();
  assert.equal(h.$('detail').children[0]?.id, 'home-usage');
  h.state.selected = '일'; h.draw();
  assert.equal(h.$('groups').children.at(-1).id, 'home-usage');
});

test('터미널을 보던 작업에서 첫 화면으로 돌아오면 사용량이 보인다', () => {
  const h = home({ sessions: [session('일', 'run')], accounts: [{ name: '가', kind: 'claude', state: 'ok', weekly: { remaining: 80 } }] });
  h.$('detail').className = 'detail-pane is-terminal-mode'; h.draw();
  assert.equal(h.$('detail').className, 'detail-pane');
});

test('찾기는 글자를 넣었을 때만 결과를 보이고, 이전 기록은 서버에서 끝까지 이어서 찾는다', async () => {
  const row = (id) => ({ id, host: 'desk', agent: 'claude', title: id });
  const h = home({ sessions: [session('배포', 'idle')], search: (url) => url.includes('after=') ? { sessions: [row('old2')], nextCursor: null, displayVersion: 'v1' } : { sessions: [row('old')], nextCursor: '5-2', displayVersion: 'v1' } });
  h.draw(); h.$('find-open').click();
  assert.equal(h.$('find-panel').hidden, false);
  assert.ok(h.section('ask'), 'an empty search keeps the first screen');
  h.state.search = '배포'; h.draw();
  assert.deepEqual(h.calls, [['found', ['배포']]]);
  h.timers.at(-1)(); await settle();
  assert.ok(h.calls.includes('/q::배포'));
  const more = h.named(h.$('groups'), '더 오래된 것 보기');
  assert.ok(more, 'more is offered while the board has more');
  more.click(); await settle();
  assert.ok(h.calls.includes('/q:5-2:배포&after='));
  assert.deepEqual([...h.state.retainedPage.rows].map((item) => item.id), ['old', 'old2']);
  assert.equal(h.state.retainedPage.placeOf(row('old2')), 'q:5-2:배포', 'a new window reads the page its row is on');
  assert.equal(h.named(h.$('groups'), '더 오래된 것 보기'), undefined);
  h.calls.length = 0; h.state.retainedPage.reload(); await settle(); await settle();
  assert.equal(h.calls.filter((call) => typeof call === 'string').length, 2, 'a changed list reads every shown page again');
  assert.deepEqual([...h.state.retainedPage.rows].map((item) => item.id), ['old', 'old2']);
  assert.match(h.$('groups').textContent, /여기서 열 수 없는 기록/, 'a found record the list cannot hold is still named');
  h.$('find-open').click();
  assert.equal(h.state.search, ''); assert.equal(h.state.retainedPage, null);
  assert.ok(h.section('ask'));
});

test('기기가 끊겼을 때만 맨 위에 한 줄이 나온다', () => {
  const h = home({ sessions: [session('일', 'run')] }); h.draw();
  assert.equal(h.$('home-down').hidden, true);
  Object.assign(h.state.snapshot.hosts[0], { ok: false, refreshing: true, fetchedAt: 1 }); h.draw();
  assert.equal(h.$('home-down').hidden, true, 'a board that has just started has not lost the device');
  h.state.snapshot.hosts[0].error = '연결 실패'; h.draw();
  assert.equal(h.$('home-down').hidden, false);
  assert.match(h.$('home-down').textContent, /책상 연결이 끊겼어요/);
});

test('분할 창 안에 든 화면은 첫 화면을 그리지 않는다', () => {
  assert.equal(home({ sessions: [], embedded: true }).draw(), false);
});
