const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 공통 블록(web/agent-blocks.js)을 가짜 DOM에서 그린다. 예제는 규격 원본 agent-ui-blocks/examples(커밋 33695a4)를 그대로 복사한
// tests/agent_blocks/examples와, 예제에 없는 종류·상태를 채운 합성 fixture(tests/agent_blocks/extra.json)다.
// 가짜 DOM은 구조·글·조작만 확인한다. 실제 모양은 tests/agent_blocks/preview.html을 브라우저로 열어 본다.
const DIR = path.join(__dirname, 'agent_blocks');
const EXAMPLES = Object.fromEntries(fs.readdirSync(path.join(DIR, 'examples')).sort()
  .map((name) => [name.replace(/\.json$/, ''), JSON.parse(fs.readFileSync(path.join(DIR, 'examples', name), 'utf8'))]));
const EXTRA = JSON.parse(fs.readFileSync(path.join(DIR, 'extra.json'), 'utf8'));
const REQUEST = '3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f';
const CHAT = `rchat_${REQUEST}`;
const ACTION = '11111111-2222-4333-8444-555555555555';

function fakeDom() {
  const dom = { active: null };
  class Node {
    constructor(tag, ns) {
      this.tag = tag; this.tagName = tag.toUpperCase(); this.ns = ns || null; this.children = []; this.parent = null;
      this.attrs = {}; this.dataset = {}; this.listeners = {}; this.className = ''; this.own = '';
      this.hidden = false; this.disabled = false; this.value = ''; this.checked = false;
    }
    get textContent() { return this.own + this.children.map((child) => child.textContent).join(''); }
    set textContent(value) { for (const child of this.children) child.parent = null; this.children = []; this.own = String(value); }
    get isConnected() { let node = this; while (node.parent) node = node.parent; return node === dom.root; }
    append(...items) { for (const item of items) { assert.ok(item instanceof Node, '노드만 붙인다(문자열을 HTML로 넣지 않는다)'); item.parent = this; this.children.push(item); } }
    replaceChildren(...items) { for (const child of this.children) child.parent = null; this.children = []; this.own = ''; this.append(...items); }
    setAttribute(name, value) { this.attrs[name] = String(value); }
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
    addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
    fire(name, event = {}) { for (const fn of this.listeners[name] || []) fn({ preventDefault() {}, currentTarget: this, target: this, ...event }); }
    click() { if (!this.disabled) this.fire('click'); }
    enter(value) { this.value = value; this.fire('input'); }
    contains(node) { for (let at = node; at; at = at.parent) if (at === this) return true; return false; }
    focus() { dom.active = this; }
    getBoundingClientRect() { return { top: 0, bottom: 0 }; }
    set innerHTML(_) { throw new Error('innerHTML은 쓰지 않는다'); }
  }
  dom.Node = Node;
  dom.root = new Node('body');
  dom.document = { createElement: (tag) => new Node(tag), createElementNS: (ns, tag) => new Node(tag, ns),
    get activeElement() { return dom.active; }, hidden: false, addEventListener() {}, querySelectorAll: () => [] };
  return dom;
}
function all(node, match, out = []) {
  if (match(node)) out.push(node);
  for (const child of node.children) all(child, match, out);
  return out;
}
const byTag = (node, tag) => all(node, (item) => item.tag === tag);
const byClass = (node, name) => all(node, (item) => item.className.split(' ').includes(name));
const shown = (node) => { for (let at = node; at; at = at.parent) if (at.hidden) return false; return true; };
const button = (node, label) => byTag(node, 'button').find((item) => item.textContent === label);

function load(confirm = () => true) {
  const dom = fakeDom();
  const context = { document: dom.document, confirm, Intl, Date, URLSearchParams };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/agent-blocks.js'), 'utf8'), context);
  return { dom, AgentBlocks: context.AgentBlocks, context };
}
function draw(blocks, options = {}) {
  const { dom, AgentBlocks } = load(options.confirm);
  const events = [];
  const box = AgentBlocks.render(blocks, { onAction: (event) => events.push(JSON.parse(JSON.stringify(event))), disabled: options.disabled });
  dom.root.append(box);
  return { box, events, AgentBlocks, dom };
}

test('예제와 합성 fixture가 13종을 모두 담고, 전부 오류 없이 종류에 맞는 블록으로 그려진다', () => {
  const groups = { ...EXAMPLES, ...EXTRA }, seen = new Set();
  const { AgentBlocks } = load();
  for (const [name, blocks] of Object.entries(groups)) {
    const { box } = draw(blocks);
    assert.equal(box.children.length, blocks.length, name);
    blocks.forEach((block, index) => {
      seen.add(block.type);
      const node = box.children[index];
      assert.equal(node.className, `agent-block ab-type-${block.type}`, `${name} ${block.id}`);
      assert.equal(node.dataset.block, block.id);
      assert.ok(node.textContent.trim() || byTag(node, 'video').length + byTag(node, 'audio').length, `${block.id}에 보이는 내용이 있다`);
    });
  }
  assert.deepEqual([...seen].sort(), [...AgentBlocks.types].sort());
  assert.equal(AgentBlocks.types.length, 13);
});

test('미리보기 데이터(preview-data.js)는 예제 파일과 어긋나지 않는다', () => {
  const { build } = require('./agent_blocks/build-preview-data.cjs');
  assert.equal(fs.readFileSync(path.join(DIR, 'preview-data.js'), 'utf8'), build(), 'node tests/agent_blocks/build-preview-data.cjs로 다시 만든다');
});

test('모르는 type, 더 높은 v, 모양이 어긋난 블록은 오류 없이 fallback 글로 보인다', () => {
  const { box } = draw([
    { id: 'x1', type: 'hologram', v: 1, fallback: '모르는 블록의 대체 글' },
    { id: 'x2', type: 'table', v: 2, columns: [], rows: [], fallback: '새 버전 표의 대체 글' },
    { id: 'x3', type: 'tabs', v: 1, tabs: [{ id: 'a', label: '가', blocks: [{ id: 'x4', type: 'later', v: 1, fallback: '탭 안 대체 글' }] }, { id: 'b', label: '나', blocks: [] }], fallback: '탭' },
    { id: 'x5', type: 'hologram', v: 1 }, null, 'text',
  ]);
  assert.equal(box.children.length, 3, '대체 글도 없는 블록과 블록이 아닌 값은 그리지 않는다');
  assert.equal(box.children[0].className, 'agent-block ab-fallback');
  assert.equal(box.children[0].textContent, '모르는 블록의 대체 글');
  assert.equal(box.children[1].textContent, '새 버전 표의 대체 글');
  assert.equal(byTag(box.children[1], 'table').length, 0);
  assert.ok(box.children[2].textContent.includes('탭 안 대체 글'));
});

test('서버 값은 글로만 넣고, 주소는 https만 링크·미디어로 쓴다', () => {
  const html = '<img src=x onerror=alert(1)>';
  const { box } = draw([
    { id: 'l1', type: 'list', v: 1, title: html, fallback: 'f', items: [{ id: 'a', title: html, url: 'https://example.com/a' },
      { id: 'b', title: '스크립트 주소', url: 'javascript:alert(1)' }, { id: 'c', title: '평문 주소', url: 'http://example.com' }] },
    ...EXTRA.media,
  ]);
  assert.equal(byTag(box, 'img').filter((node) => node.src !== 'https://example.com/creative.png').length, 0);
  assert.ok(box.textContent.includes(html), '태그 모양의 글은 글자 그대로 보인다');
  const links = byTag(box.children[0], 'a');
  assert.deepEqual(links.map((node) => node.href), ['https://example.com/a']);
  assert.equal(links[0].rel, 'noopener noreferrer');
  // 미디어: https 그림·영상·음성은 그 요소로, https가 아닌 주소는 설명 글로만.
  assert.equal(byTag(box, 'img')[0].alt, EXTRA.media[0].alt);
  assert.equal(byTag(box, 'video')[0].controls, true);
  assert.equal(byTag(box, 'audio').length, 1);
  const plain = box.children[4];
  assert.equal(byTag(plain, 'img').length, 0);
  assert.equal(byTag(plain, 'a').length, 0);
  assert.ok(plain.textContent.includes('https가 아닌 주소의 그림'));
  // 불러오지 못하면(보안 정책 등) 설명 글과 원본 링크로 바뀐다.
  byTag(box, 'img')[0].fire('error');
  assert.equal(byTag(box.children[1], 'img').length, 0);
  assert.equal(byTag(box.children[1], 'a')[0].href, 'https://example.com/creative.png');
});

test('승인: 버튼을 누르면 그 블록을 잠그고 조작을 내보내며, update로 받은 상태대로 다시 그린다', () => {
  const block = EXAMPLES.approval[0];
  const { box, events, AgentBlocks } = draw([block]);
  const node = box.children[0];
  assert.ok(node.textContent.includes('변경 승인 요청 #1 · sample-ads-us'));
  const detail = byTag(node, 'details')[0];
  assert.equal(byTag(detail, 'summary')[0].textContent, '실제로 보낼 요청 보기');
  assert.equal(byTag(detail, 'pre')[0].textContent, block.detail);
  assert.ok(node.textContent.includes('오후 10:41까지 승인하지 않으면 만료됩니다.'));
  assert.equal(button(node, '승인').className, 'ab-btn ab-primary');
  button(node, '승인').click();
  assert.deepEqual(events, [{ blockId: 'ap1', action: 'approve', values: {} }]);
  assert.ok(byTag(node, 'button').every((item) => item.disabled), '누른 뒤 그 블록의 버튼을 잠근다');
  assert.equal(node.dataset.busy, '1');
  button(node, '취소').click(); button(node, '승인').click();
  assert.equal(events.length, 1, '잠긴 동안에는 다시 내보내지 않는다');
  // 보내지 못했으면 잠금을 푼다.
  assert.equal(AgentBlocks.unlock(box, 'ap1'), true);
  assert.ok(byTag(node, 'button').every((item) => !item.disabled));
  // 서버가 돌려준 블록으로 같은 자리를 다시 그린다.
  const expect = { approved: '승인됨 · 실행 중', running: '승인됨 · 실행 중', done: '완료 · 일예산 $5.00 적용 확인', rejected: '취소함 · 변경하지 않았습니다',
    expired: '만료됨 · 실행하지 않았습니다', superseded: '새 요청으로 대체됨 · 이 요청은 실행하지 않습니다', failed: '실패 · 일예산 $5.00 적용 확인', unavailable: '일예산 $5.00 적용 확인' };
  for (const [status, text] of Object.entries(expect)) {
    assert.equal(AgentBlocks.update(box, { ...block, status, actions: [], result: status === 'rejected' ? undefined : '일예산 $5.00 적용 확인' }), true);
    assert.equal(box.children[0], node, '같은 노드를 다시 쓴다');
    assert.equal(byTag(node, 'button').length, 0, status);
    assert.equal(byClass(node, 'ab-state')[0].textContent, status === 'approved' || status === 'running' ? `${text} · 일예산 $5.00 적용 확인` : text);
  }
  assert.equal(AgentBlocks.update(box, { ...block, id: 'other' }), false);
});

test('확인 문구가 있는 버튼은 확인을 받아야 내보내고, disabled면 보기만 한다', () => {
  let answer = false;
  const table = EXTRA.data[0];
  const first = draw([table], { confirm: () => answer });
  const reorder = byTag(first.box, 'button').filter((node) => node.textContent === '재발주');
  reorder[1].click();
  assert.equal(first.events.length, 0);
  assert.equal(reorder[1].disabled, false, '확인을 취소하면 잠그지 않는다');
  answer = true; reorder[1].click();
  assert.deepEqual(first.events, [{ blockId: 'tb2', action: 'reorder', values: { row: 1 } }]);
  const view = draw(EXAMPLES.approval, { disabled: true });
  assert.ok(byTag(view.box, 'button').every((node) => node.disabled));
  button(view.box, '승인').fire('click');
  assert.equal(view.events.length, 0);
});

test('선택지 화면 전용 확장: x_instant는 누르는 즉시 내보내고 잠그지 않으며, x_chips·x_plain은 모양만 바꾼다', () => {
  // 규격 밖 필드라 서버 검증기는 받지 않는다(화면이 자기 데이터를 블록으로 바꿀 때만 쓴다).
  const block = { ...EXAMPLES.choice[0], id: 'quick', x_instant: true, x_chips: true, x_plain: true };
  const view = draw([block]);
  const options = byClass(view.box, 'ab-option');
  assert.equal(byTag(view.box, 'button').length, 3);  // 제출 버튼이 없다
  assert.equal(byClass(view.box, 'ab-kind').length + byClass(view.box, 'ab-title').length, 0);  // 머리줄 없이
  assert.equal(view.box.children[0].className, 'agent-block ab-type-choice ab-plain');
  assert.equal(byClass(view.box, 'ab-options')[0].className, 'ab-options ab-chips');
  assert.equal(byClass(view.box, 'ab-options')[0].attrs['aria-label'], block.question);  // 질문은 읽어 주는 이름으로 남는다
  assert.ok(options[0].textContent.includes('추천') && options[0].textContent.includes('6일 뒤 입고'));
  options[2].click();
  assert.deepEqual(view.events, [{ blockId: 'quick', action: 'submit', values: { selected: ['keep'] } }]);
  // 고른 표시도 잠금도 없다: 호출자가 받지 않았어도 같은 선택지를 다시 누를 수 있다.
  assert.ok(options.every((node) => !node.disabled && node.attrs['aria-pressed'] === undefined));
  assert.equal(view.box.children[0].dataset.busy, undefined);
  options[2].click(); options[0].click();
  assert.deepEqual(view.events.map((event) => event.values.selected[0]), ['keep', 'keep', 'air']);
  // 보기 전용이면 내보내지 않는다. 호출자가 잠그면(lock) 풀 때까지 눌리지 않는다.
  const shownOnly = draw([block], { disabled: true });
  assert.ok(byClass(shownOnly.box, 'ab-option').every((node) => node.disabled));
  view.AgentBlocks.lock(view.box, 'quick'); options[1].click();
  view.AgentBlocks.unlock(view.box, 'quick'); options[1].click();
  assert.equal(view.events.length, 4); assert.equal(view.events[3].values.selected[0], 'ads');
  // 머리줄만 살리는 조합: x_instant만 주면 카드·머리줄은 그대로, 세로 목록이다.
  const carded = draw([{ ...EXAMPLES.choice[0], x_instant: true }]);
  assert.equal(carded.box.children[0].className, 'agent-block ab-type-choice');
  assert.equal(byClass(carded.box, 'ab-title')[0].textContent, block.question);
  assert.equal(byClass(carded.box, 'ab-options')[0].className, 'ab-options');
  // 끝난 선택지는 확장 필드가 있어도 상태 줄로 보인다.
  const done = draw([{ ...block, status: 'answered', selected: ['keep'] }]);
  assert.equal(byClass(done.box, 'ab-state')[0].textContent, '선택함 · 그대로 두기');
});

test('선택지: 하나 고르기는 고른 뒤에만 보낼 수 있고, 여러 개 고르기는 개수 범위와 찾기를 지킨다', () => {
  const { free_text, ...legacy } = EXAMPLES.choice[0];
  const single = draw([legacy]);
  assert.equal(free_text, true);
  assert.equal(byClass(single.box, 'ab-choice-text').length, 0);
  const options = byClass(single.box, 'ab-option'), submit = button(single.box, '이대로 진행');
  assert.equal(options.length, 3);
  assert.ok(options[0].textContent.includes('추천'));
  assert.ok(options[0].textContent.includes('6일 뒤 입고 · 운송비 약 38만원 추가'));
  assert.equal(submit.disabled, true);
  options[0].click(); options[2].click();
  assert.deepEqual(options.map((node) => node.attrs['aria-pressed']), ['false', 'false', 'true']);
  assert.equal(submit.disabled, false);
  submit.click();
  assert.deepEqual(single.events, [{ blockId: 'ch1', action: 'submit', values: { selected: ['keep'] } }]);
  assert.ok(options.every((node) => node.disabled));
  single.AgentBlocks.update(single.box, { ...EXAMPLES.choice[0], status: 'answered', selected: ['keep'] });
  assert.equal(byClass(single.box, 'ab-state')[0].textContent, '선택함 · 그대로 두기');

  const multi = draw([EXTRA.inputs[0]]);
  const chips = byClass(multi.box, 'ab-option'), send = button(multi.box, '이 상품에 적용'), count = byClass(multi.box, 'ab-fine').find((node) => node.attrs.role === 'status');
  assert.deepEqual(chips.map((node) => node.attrs['aria-pressed']), ['true', 'false', 'true', 'false', 'false']);
  assert.equal(count.textContent, '2개 선택');
  chips[1].click(); chips[3].click();
  assert.equal(count.textContent, '4개 선택 · 3개까지 고를 수 있어요');
  assert.equal(send.disabled, true);
  chips[0].click();
  const search = byTag(multi.box, 'input')[0];
  search.enter('선스');
  assert.deepEqual(chips.map((node) => node.hidden), [true, false, true, true, true]);
  search.enter('');
  assert.ok(chips.every((node) => !node.hidden));
  send.click();
  assert.deepEqual(multi.events, [{ blockId: 'ch2', action: 'submit', values: { selected: ['p2', 'p3', 'p4'] } }]);
});

test('직접 입력은 열린 지원 카드에만 있고, 단일 선택과 글은 서로 바뀐다', () => {
  const [block, answered] = EXAMPLES.choice;
  const disabled = draw([{ ...block, free_text: false }, { ...block, x_instant: true }, { ...block, status: 'expired' }, answered]);
  assert.equal(byClass(disabled.box, 'ab-choice-text').length, 0);
  assert.equal(byClass(disabled.box, 'ab-state').at(-1).textContent, '선택함 · 재고 현황 · 직접 입력: 지난주와 비교해 주세요.');

  const { box, events, AgentBlocks } = draw([block]);
  const input = byClass(box, 'ab-choice-text')[0], submit = button(box, '이대로 진행');
  const options = byClass(box, 'ab-option');
  assert.equal(input.type, 'text');
  assert.equal(input.placeholder, '직접 입력');
  assert.equal(input.attrs['aria-label'], '직접 입력');
  input.enter('   ');
  assert.equal(submit.disabled, true);
  input.enter('다음 주에 다시 확인');
  options[0].click();
  assert.equal(input.value, '');
  assert.equal(options[0].attrs['aria-pressed'], 'true');
  input.enter('  다음 주에 다시 확인  ');
  assert.ok(options.every((node) => node.attrs['aria-pressed'] === 'false'));
  input.fire('keydown', { key: 'Enter', isComposing: true });
  input.fire('keydown', { key: 'Enter', keyCode: 229 });
  assert.deepEqual(events, []);
  input.fire('keydown', { key: 'Enter', isComposing: false });
  assert.deepEqual(events, [{ blockId: 'ch1', action: 'submit', values: { selected: [], text: '다음 주에 다시 확인' } }]);
  assert.equal(input.disabled, true);
  assert.equal(input.value, '  다음 주에 다시 확인  ');
  AgentBlocks.unlock(box, block.id);
  assert.equal(input.disabled, false);
  assert.equal(input.value, '  다음 주에 다시 확인  ');
});

test('직접 입력은 공백을 뺀 유니코드 문자 500개까지 그대로 보내고 초과한 글은 남긴다', () => {
  const block = EXAMPLES.choice[0];
  for (const text of ['가'.repeat(500), '😀'.repeat(251), '😀'.repeat(500), '가😀'.repeat(250)]) {
    const { box, events } = draw([block]);
    const input = byClass(box, 'ab-choice-text')[0];
    const raw = `\u00a0${text}\u3000`;
    // 브라우저의 maxlength는 붙여넣은 문자열을 UTF-16 단위로 자른다.
    input.enter(raw.slice(0, input.maxLength ?? raw.length));
    assert.equal(input.value, raw);
    const tooLong = text + '가'.repeat(501 - [...text].length);
    input.enter(tooLong);
    assert.equal(input.value, tooLong);
    assert.equal(input.attrs['aria-invalid'], 'true');
    assert.equal(button(box, '이대로 진행').disabled, true);
    input.fire('keydown', { key: 'Enter' });
    assert.deepEqual(events, []);
    input.enter(`\t${text}`);
    assert.equal(input.attrs['aria-invalid'], 'true');
    input.enter(raw);
    assert.equal(input.attrs['aria-invalid'], 'false');
    input.fire('keydown', { key: 'Enter' });
    assert.deepEqual(events, [{ blockId: block.id, action: 'submit', values: { selected: [], text } }]);
  }
});

test('같은 열린 선택지를 갱신할 때 공백 초안과 단일 선택을 보존하고 지원이 꺼지면 입력을 닫는다', () => {
  const block = EXAMPLES.choice[0];
  const { box, events, AgentBlocks } = draw([block]);
  byClass(box, 'ab-option')[0].click();
  byClass(box, 'ab-choice-text')[0].enter('  ');
  AgentBlocks.update(box, { ...block, question: '같은 카드의 새 질문' });
  assert.equal(byClass(box, 'ab-choice-text')[0].value, '  ');
  assert.equal(byClass(box, 'ab-option')[0].attrs['aria-pressed'], 'true');
  button(box, '이대로 진행').click();
  assert.deepEqual(events, [{ blockId: block.id, action: 'submit', values: { selected: ['air'] } }]);
  AgentBlocks.update(box, { ...block, free_text: false });
  assert.equal(byClass(box, 'ab-choice-text').length, 0);
  AgentBlocks.update(box, block);
  assert.equal(byClass(box, 'ab-choice-text')[0].value, '');
});

test('복수 선택에 글을 함께 보내면 최소 개수만 완화한다', () => {
  const block = { ...EXTRA.inputs[0], selected: [], free_text: true, min: 2, max: 2 };
  const { box, events } = draw([block]);
  const options = byClass(box, 'ab-option'), submit = button(box, '이 상품에 적용');
  options[0].click();
  assert.equal(submit.disabled, true);
  byClass(box, 'ab-choice-text')[0].enter('우선 한 곳만 적용');
  assert.equal(submit.disabled, false);
  options[1].click(); options[2].click();
  assert.equal(submit.disabled, true);
  options[1].click(); options[2].click();
  submit.click();
  assert.deepEqual(events, [{ blockId: block.id, action: 'submit', values: { selected: [block.options[0].id], text: '우선 한 곳만 적용' } }]);
});

test('폼: 9종 입력을 그리고 규칙을 화면에서 바로 검사해, 통과해야 보낼 수 있다', () => {
  const { box, events } = draw([EXTRA.inputs[2]]);
  const fields = Object.fromEntries(EXTRA.inputs[2].fields.map((field, index) => [field.id, byClass(box, 'ab-field-box')[index]]));
  const input = (id) => all(fields[id], (node) => ['input', 'textarea', 'select'].includes(node.tag))[0];
  const error = (id) => { const node = byClass(fields[id], 'ab-error')[0]; return node.hidden ? '' : node.textContent; };
  assert.deepEqual(Object.keys(fields).map((id) => `${input(id).tag}:${input(id).type || ''}`),
    ['input:text', 'input:text', 'textarea:', 'input:number', 'input:date', 'input:time', 'input:datetime-local', 'select:', 'input:checkbox', 'input:range']);
  const submit = button(box, '등록 요청');
  assert.equal(submit.disabled, true);
  // 처음부터 어긋난 값은 바로 알리고, 빈 필수 칸은 손대기 전에는 조용하다.
  assert.equal(error('qty'), '100개 이상으로 입력해 주세요.');
  assert.equal(input('qty').attrs['aria-invalid'], 'true');
  assert.equal(error('name'), '');
  input('name').enter('가'); assert.equal(error('name'), '2자 이상 입력해 주세요.');
  input('name').enter('열한 글자를 넘는 긴 이름'); assert.equal(error('name'), '10자 이하로 입력해 주세요.');
  input('name').enter(''); assert.equal(error('name'), '꼭 입력해 주세요.');
  input('name').enter('연말 기획전'); assert.equal(error('name'), '');
  input('code').enter('ab-1'); assert.equal(error('code'), 'AB-123 모양으로 적어 주세요.');
  input('code').enter('AB-1234'); assert.equal(error('code'), 'AB-123 모양으로 적어 주세요.', '값 전체가 형식에 맞아야 한다');
  input('code').enter('AB-123'); assert.equal(error('code'), '');
  input('qty').enter('3000'); assert.equal(error('qty'), '2,000개 이하로 입력해 주세요.');
  input('qty').enter('abc'); assert.equal(error('qty'), '숫자로 입력해 주세요.');
  input('qty').enter('500'); assert.equal(error('qty'), '');
  assert.equal(submit.disabled, true, '날짜·채널·확인란이 아직 비었다');
  input('day').enter('2026-12-08');
  input('channel').value = 'own'; input('channel').fire('change');
  assert.equal(submit.disabled, true);
  input('agree').checked = true; input('agree').fire('change');
  assert.equal(submit.disabled, false);
  input('agree').checked = false; input('agree').fire('change');
  assert.equal(error('agree'), '확인란을 선택해 주세요.');
  assert.equal(submit.disabled, true);
  input('agree').checked = true; input('agree').fire('change');
  input('rate').enter('25');
  assert.equal(byClass(fields.rate, 'ab-slider-value')[0].textContent, '25%');
  submit.click();
  assert.deepEqual(events, [{ blockId: 'fm2', action: 'submit',
    values: { name: '연말 기획전', code: 'AB-123', qty: 500, day: '2026-12-08', open_at: '10:00', channel: 'own', agree: true, rate: 25 } }]);
  assert.ok(Object.keys(fields).every((id) => input(id).disabled), '보낸 뒤에는 입력도 잠근다');

  // 예제 폼은 처음 값이 모두 맞아 바로 보낼 수 있다. 보낸 폼은 값 요약으로 보인다.
  const example = draw(EXAMPLES.form);
  button(example.box, '보내기').click();
  assert.deepEqual(example.events[0].values, { qty: 500, way: 'air', date: '2026-12-08', budget: 5 });
  assert.equal(byClass(draw([EXTRA.inputs[3]]).box, 'ab-state')[0].textContent, '보냄 · 500개, 항공');
});

test('진행·목록·할 일: 중지, 줄 버튼, 완료 표시를 규격의 조작 이름과 값으로 내보낸다', () => {
  const progress = draw(EXAMPLES.progress);
  const steps = byClass(progress.box.children[0], 'ab-step');
  assert.deepEqual(steps.map((node) => node.className), ['ab-step ab-step-done', 'ab-step ab-step-now', 'ab-step ab-step-todo', 'ab-step ab-step-todo']);
  assert.equal(steps[1].attrs['aria-current'], 'step');
  assert.ok(steps[1].textContent.includes('(진행 중)'), '상태를 색만이 아니라 글로도 말한다');
  assert.ok(progress.box.children[0].textContent.includes('2/4 단계'));
  assert.equal(button(progress.box.children[1], '중지'), undefined, 'can_stop이 아니면 중지 버튼이 없다');
  assert.ok(progress.box.children[1].textContent.includes('입고 예정 12월 8일'));
  button(progress.box, '중지').click();
  assert.deepEqual(progress.events, [{ blockId: 'pg1', action: 'stop', values: {} }]);

  const mixed = draw(EXAMPLES.list_tasks_draft_receipt);
  const rowButtons = byTag(mixed.box.children[0], 'button');
  assert.equal(rowButtons[1].attrs['aria-label'], '초안 보기: 물류사');
  rowButtons[1].click();
  const check = byTag(mixed.box.children[1], 'input')[0];
  assert.equal(check.type, 'checkbox');
  assert.ok(mixed.box.children[1].textContent.includes('기한 12월 5일'));
  check.checked = true; check.fire('change');
  button(mixed.box.children[2], '보내기').click();
  assert.deepEqual(mixed.events, [{ blockId: 'ls1', action: 'draft', values: { item: 'm2' } },
    { blockId: 'tk1', action: 'toggle', values: { item: 't1', done: true } }, { blockId: 'dr1', action: 'send', values: {} }]);
  assert.equal(byClass(mixed.box.children[3], 'ab-state')[0].textContent, '실행 완료');
  assert.equal(byTag(mixed.box.children[3], 'summary')[0].textContent, '기술 상세 보기');
});

test('표: 정렬과 표기(number·currency·percent·delta·date)를 통일하고 줄 버튼을 단다', () => {
  const { box, AgentBlocks } = draw([EXAMPLES.table_chart_metric[1], EXTRA.data[0]]);
  const cells = (node) => byTag(node, 'tr').map((row) => row.children.map((cell) => cell.textContent));
  assert.deepEqual(cells(box.children[0]), [['채널', '매출', '전일 대비'], ['쿠팡', '412만원', '+8%'], ['네이버', '268만원', '-3%'], ['자사몰', '95만원', '+12%']]);
  const delta = byTag(box.children[0], 'td').filter((cell) => cell.className.includes('ab-up') || cell.className.includes('ab-down'));
  assert.deepEqual(delta.map((cell) => cell.className), ['ab-right ab-up', 'ab-right ab-down', 'ab-right ab-up']);
  assert.equal(byTag(box.children[0], 'th')[0].attrs.scope, 'col');
  const wrap = byClass(box.children[1], 'ab-table-wrap')[0];
  assert.equal(wrap.attrs.role, 'region');
  assert.equal(wrap.tabIndex, 0, '좁은 화면에서 가로로 미는 영역을 키보드로도 닿을 수 있다');
  const rows = cells(box.children[1]);
  assert.deepEqual(rows[1].slice(0, 6), ['스포츠 선크림', '18,900원', '$13.5', '42.5%', '+120개', '12월 8일']);
  assert.deepEqual(rows[2].slice(1, 6), ['15,000원', '$10.9', '31%', '-40개', '2027년 1월 15일']);
  assert.deepEqual(rows[3].slice(1, 6), ['–', '$9', '26.5%', '0개', '미정']);
  assert.equal(byTag(box.children[1], 'th')[5].className, 'ab-center');
  assert.equal(AgentBlocks.formatValue(-0.031, 'delta', ''), '-3.1%');
  assert.equal(AgentBlocks.formatValue(-12.5, 'currency', '$'), '-$12.5');
  assert.equal(AgentBlocks.formatValue('글', 'number', '개'), '글');
});

test('차트: 막대·선·면적·원을 SVG로 그리고 값을 접근성 이름에 담는다', () => {
  const { box } = draw([EXAMPLES.table_chart_metric[2], ...EXTRA.data.slice(1, 5)]);
  const figure = (index) => byClass(box.children[index], 'ab-chart')[0];
  for (let index = 0; index < 5; index++) {
    assert.equal(figure(index).attrs.role, 'img');
    assert.ok(byTag(figure(index), 'svg').every((node) => node.ns === 'http://www.w3.org/2000/svg' && node.attrs['aria-hidden'] === 'true'));
  }
  assert.equal(figure(0).attrs['aria-label'], '채널별 매출 막대 그래프. 매출: 쿠팡 412만원, 네이버 268만원, 자사몰 95만원');
  assert.deepEqual(byTag(figure(0), 'rect').map((node) => node.attrs.width), ['100.00%', '65.05%', '23.06%']);
  assert.equal(byTag(figure(1), 'polyline').length, 2);
  assert.equal(byTag(figure(1), 'polyline')[0].attrs.points.split(' ').length, 7);
  assert.deepEqual(byClass(box.children[1], 'ab-legend')[0].children.map((node) => node.textContent), ['이번 주', '지난주']);
  assert.equal(byTag(figure(2), 'polygon').length, 1);
  assert.equal(byTag(figure(3), 'path').length, 3);
  assert.ok(figure(3).textContent.includes('412만원 · 53.2%'));
  assert.equal(byTag(figure(4), 'rect').length, 4);
  // 값이 없거나 모두 0인 차트도 멈추지 않는다.
  const empty = draw([{ id: 'c0', type: 'chart', v: 1, kind: 'pie', labels: ['가'], series: [{ name: '값', values: [0] }], fallback: 'f' },
    { id: 'c1', type: 'chart', v: 1, kind: 'line', labels: ['가'], series: [{ name: '값', values: [3] }], fallback: 'f' }]);
  assert.ok(empty.box.children[0].textContent.includes('표시할 값이 없어요.'));
  assert.equal(byTag(empty.box.children[1], 'polyline').length, 1);
});

test('지표와 탭: 주 지표를 크게 보이고, 탭은 누르기·화살표로 바꾸며 선택 상태를 알린다', () => {
  const metric = draw([EXAMPLES.table_chart_metric[0]]).box.children[0];
  assert.equal(byClass(metric, 'ab-big')[0].textContent, '775만원');
  assert.equal(byClass(metric, 'ab-delta')[0].className, 'ab-delta ab-ok');
  assert.equal(byClass(metric, 'ab-metric').length, 3);

  const { box, dom } = draw(EXAMPLES.tabs_media);
  const tabs = byTag(box, 'button'), panels = byClass(box, 'ab-panel');
  assert.equal(byClass(box, 'ab-tabs')[0].attrs.role, 'tablist');
  assert.deepEqual(tabs.map((node) => [node.attrs.role, node.attrs['aria-selected'], node.tabIndex]), [['tab', 'true', 0], ['tab', 'false', -1]]);
  assert.deepEqual(panels.map((node) => node.hidden), [false, true]);
  assert.equal(panels[1].attrs['aria-labelledby'], tabs[1].id);
  assert.ok(shown(byClass(panels[0], 'ab-metric')[0]) && panels[0].textContent.includes('¥41,200'));
  tabs[1].click();
  assert.deepEqual(panels.map((node) => node.hidden), [true, false]);
  assert.ok(panels[1].textContent.includes('$2,140'));
  tabs[1].fire('keydown', { key: 'ArrowRight' });
  assert.equal(tabs[0].attrs['aria-selected'], 'true');
  assert.equal(dom.active, tabs[0], '화살표로 옮기면 초점도 따라간다');
  tabs[0].fire('keydown', { key: 'End' });
  assert.equal(tabs[1].attrs['aria-selected'], 'true');
  tabs[1].fire('keydown', { key: 'ArrowLeft' });
  assert.deepEqual(panels.map((node) => node.hidden), [false, true]);
});

test('탭 안의 블록도 자기 id로 조작을 내보내고 update로 다시 그린다', () => {
  const inner = { ...EXAMPLES.choice[0], id: 'inner' };
  const { box, events, AgentBlocks } = draw([{ id: 'tabs', type: 'tabs', v: 1, fallback: 'f',
    tabs: [{ id: 'a', label: '가', blocks: [inner] }, { id: 'b', label: '나', blocks: [EXAMPLES.table_chart_metric[0]] }] }]);
  byClass(box, 'ab-option')[1].click();
  button(box, '이대로 진행').click();
  assert.deepEqual(events, [{ blockId: 'inner', action: 'submit', values: { selected: ['ads'] } }]);
  assert.equal(byTag(box, 'button').filter((node) => node.attrs.role === 'tab').every((node) => !node.disabled), true, '탭 전환은 잠기지 않는다');
  assert.equal(AgentBlocks.update(box, { ...inner, status: 'answered', selected: ['ads'] }), true);
  assert.ok(box.textContent.includes('선택함 · 광고 예산 30% 줄여 버티기'));
});

// ── 홀릭이·뷰링이 창(web/holicii.js)에 붙인 모습 ──
function agentWindow(routes, { agent = 'holicii', blocks = true } = {}) {
  const dom = fakeDom(), nodes = {}, log = [], timers = [];
  for (const id of ['dialog', 'open', 'badge', 'side', 'main', 'menu', 'scrim', 'messages', 'status', 'subject', 'form', 'input', 'chips', 'close', 'hint', 'send', 'banner'])
    for (const name of ['holicii', 'beuring']) { nodes[`${name}-${id}`] = new dom.Node('div'); dom.root.append(nodes[`${name}-${id}`]); }
  for (const name of ['holicii', 'beuring']) {
    const dialog = nodes[`${name}-dialog`];
    dialog.showModal = () => { dialog.open = true; }; dialog.close = () => { dialog.open = false; dialog.fire('close'); };
    nodes[`${name}-form`].requestSubmit = () => nodes[`${name}-form`].fire('submit');
    nodes[`${name}-side`].querySelector = () => null; nodes[`${name}-side`].querySelectorAll = () => [];
  }
  const uuids = [ACTION, '22222222-3333-4444-8555-666666666666'];
  const context = { document: Object.assign(dom.document, { getElementById: (id) => nodes[id] }), window: {}, TextEncoder, Intl, Date,
    confirm: () => true, crypto: { randomUUID: () => uuids.shift(), subtle: {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    setTimeout: (fn, ms) => { timers.push([fn, ms]); return timers.length; }, clearTimeout() {} };
  if (blocks) vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/agent-blocks.js'), 'utf8'), context);
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/holicii.js'), 'utf8'), context);
  const call = async (url, options = {}) => {
    log.push({ path: url, method: options.method || 'GET', body: options.body && JSON.parse(JSON.stringify(options.body)) });
    const route = routes[`${options.method || 'GET'} ${url}`];
    if (!route) throw Object.assign(new Error('없는 경로'), { status: 404 });
    return typeof route === 'function' ? route(options) : route;
  };
  const app = context.window[agent === 'holicii' ? 'SessionholicHolicii' : 'SessionholicBeuring'];
  return { nodes, app, call, log, messages: nodes[`${agent}-messages`], open: nodes[`${agent}-open`], status: nodes[`${agent}-status`], dom, timers };
}
const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(setImmediate); };
const REPLY_AT = '2026-12-03T11:41:00.000Z';
function chatWith(blocks, extra = {}) {
  return { id: CHAT, title: '예산 변경', state: 'completed', readThrough: null, attention: 'unread',
    messages: [{ requestId: REQUEST, text: '예산 1달러 올려 줘', at: '2026-12-03T11:40:00.000Z', state: 'completed',
      reply: '변경안을 올렸습니다.\n\n변경 승인 요청 #1 … `승인 1`을 보내 주세요.', replyAt: REPLY_AT, body: '변경안을 올렸습니다. 확인 후 승인해 주세요.', blocks, ...extra }] };
}
const listed = { chats: [{ id: CHAT, title: '예산 변경', state: 'completed', updatedAt: REPLY_AT, lastReplyAt: REPLY_AT, readThrough: null, attention: 'unread' }] };

test('홀릭이 창: 블록이 있는 답은 body 글로 그리고 승인은 글 위·나머지는 아래에 두며, 능력(blocks=1)을 알린다', async () => {
  const blocks = [EXAMPLES.table_chart_metric[1], EXAMPLES.approval[0]];
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': listed,
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: chatWith(blocks) });
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const row = w.messages.children[1];
  assert.equal(row.className, 'woni-message assistant');
  const order = row.children.map((node) => node.className);
  assert.deepEqual(order, ['sr-only', 'agent-blocks is-top', 'woni-message-body', 'woni-answer-time', 'agent-blocks']);
  assert.equal(row.children[1].children[0].dataset.block, 'ap1');
  assert.equal(row.children[2].textContent, '변경안을 올렸습니다. 확인 후 승인해 주세요.', 'reply 대신 body를 보인다');
  assert.equal(row.children[4].children[0].dataset.block, 'tb1');
  assert.ok(!row.textContent.includes('승인 1'), '블록 대체본이 든 reply는 보이지 않는다');
});

test('홀릭이 창: 블록이 없거나 agent-blocks.js가 없으면 지금처럼 reply만 그리고 주소도 그대로다', async () => {
  const plain = chatWith(undefined);
  const without = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': listed,
    [`GET /api/holicii/chat?id=${CHAT}`]: chatWith([EXAMPLES.approval[0]]) }, { blocks: false });
  await without.app.check(without.call); without.open.fire('click'); await flush();
  without.nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  assert.deepEqual(without.messages.children[1].children.map((node) => node.className), ['sr-only', 'woni-message-body', 'woni-answer-time']);
  assert.ok(without.messages.children[1].textContent.includes('승인 1'));
  assert.ok(without.log.every((item) => !item.path.includes('blocks=1')));

  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': listed, [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: plain });
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  assert.deepEqual(w.messages.children[1].children.map((node) => node.className), ['sr-only', 'woni-message-body', 'woni-answer-time']);
  assert.equal(w.messages.children[1].children[1].textContent, plain.messages[0].reply);
});

test('뷰링이 창: 승인 버튼은 그 답까지 읽음을 먼저 보낸 뒤 조작을 보내고, 돌려받은 블록으로 바꾼 다음 대화를 다시 읽는다', async () => {
  const approval = EXAMPLES.approval[0];
  let current = [approval];
  const w = agentWindow({ 'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring/health': { ok: true, screen: 'ready' }, 'GET /api/beuring': listed,
    [`GET /api/beuring/chat?id=${CHAT}&blocks=1`]: () => chatWith(current),
    'POST /api/beuring/read': (options) => ({ readThrough: options.body.through }),
    'POST /api/beuring/action': () => { current = [{ ...approval, status: 'running', actions: [] }];
      return { chatId: CHAT, requestId: null, state: null, duplicate: false, ok: true, block: current[0] }; },
  }, { agent: 'beuring' });
  // 답 말풍선의 끝이 화면 밖이라 아직 읽음으로 보내지 않은 상태에서 누른다.
  w.messages.getBoundingClientRect = () => ({ top: 0, bottom: -10 });
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes['beuring-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const before = w.log.length;
  button(w.messages, '승인').click();
  assert.ok(byTag(w.messages, 'button').filter((node) => ['승인', '취소'].includes(node.textContent)).every((node) => node.disabled));
  assert.ok(w.messages.textContent.includes('보내는 중…'));
  await flush();
  const sent = w.log.slice(before).filter((item) => item.method === 'POST');
  assert.deepEqual(sent, [{ path: '/api/beuring/read', method: 'POST', body: { chat_id: CHAT, through: REPLY_AT } },
    { path: '/api/beuring/action', method: 'POST', body: { request_id: ACTION, chat_id: CHAT, block_id: 'ap1', action: 'approve' } }]);
  assert.ok(!w.log.slice(0, before).some((item) => item.method === 'POST'));
  assert.ok(w.log.slice(w.log.findIndex((item) => item.path === '/api/beuring/action')).some((item) => item.path === `/api/beuring/chat?id=${CHAT}&blocks=1`), '조작 뒤 대화를 다시 불러온다');
  assert.equal(byClass(w.messages, 'ab-state')[0].textContent, '승인됨 · 실행 중');
  assert.equal(button(w.messages, '승인'), undefined);
  assert.ok(!w.messages.textContent.includes('보내는 중…'));
});

test('홀릭이 창: 결과가 불명이면 같은 요청 ID·같은 값으로만 다시 보내고, 확정 거절이면 버튼을 되살리고 알린다', async () => {
  let attempts = 0, refuse = false;
  const form = EXAMPLES.form[0];
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': { chats: [{ ...listed.chats[0], readThrough: REPLY_AT, attention: null }] },
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => chatWith([form, EXAMPLES.list_tasks_draft_receipt[0]], { readThrough: REPLY_AT }),
    'POST /api/holicii/action': () => {
      attempts++;
      if (refuse) throw Object.assign(new Error('RYAN_APP_BLOCK_CLOSED'), { status: 409 });
      if (attempts === 1) throw Object.assign(new Error('HOLICII_UNAVAILABLE'), { status: 503 });
      return { chatId: CHAT, requestId: null, state: null, duplicate: true, ok: true };
    } });
  const chat = chatWith([form, EXAMPLES.list_tasks_draft_receipt[0]]); chat.readThrough = REPLY_AT;
  w.call = ((inner) => async (url, options) => (url.includes('/chat?') ? (await inner(url, options), chat) : inner(url, options)))(w.call);
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  // 초점이 폼의 숫자 칸에 남아 있어도(버튼을 눌러도 초점이 옮겨 가지 않는 브라우저) 조작 상태가 바뀌면 다시 그린다.
  w.dom.active = byTag(w.messages, 'input').find((node) => node.type === 'number');
  button(w.messages, '보내기').click(); await flush();
  const posts = () => w.log.filter((item) => item.method === 'POST');
  assert.equal(posts().length, 1, '이미 읽은 답이면 읽음을 다시 보내지 않는다');
  assert.deepEqual(posts()[0].body, { request_id: ACTION, chat_id: CHAT, block_id: 'fm1', action: 'submit', values: { qty: 500, way: 'air', date: '2026-12-08', budget: 5 } });
  assert.ok(w.messages.textContent.includes('눌렀는지 확인하지 못했어요.'));
  assert.equal(button(w.messages, '보내기').disabled, true, '불명인 동안 그 블록은 잠겨 있다');
  button(w.messages, '다시 시도').click(); await flush();
  assert.equal(posts().length, 2);
  assert.deepEqual(posts()[1].body, posts()[0].body);
  assert.ok(!w.messages.textContent.includes('눌렀는지 확인하지 못했어요.'));
  assert.equal(button(w.messages, '보내기').disabled, false, '블록이 바뀌지 않는 조작은 끝나면 다시 누를 수 있다');
  // 확정 거절: 새 조작은 새 요청 ID로 나가고, 거절되면 안내하고 버튼을 되살린다.
  refuse = true;
  const drafts = byTag(w.messages, 'button').filter((node) => node.textContent === '초안 보기');
  drafts[0].click(); await flush();
  assert.equal(posts()[2].body.request_id, '22222222-3333-4444-8555-666666666666');
  assert.deepEqual(posts()[2].body.values, { item: 'm1' });
  assert.equal(w.status.textContent, '처리하지 못했어요. 처리하지 못했어요(RYAN_APP_BLOCK_CLOSED).');
  assert.equal(drafts[0].disabled, false);
});

test('홀릭이 창: 거절된 할 일 체크는 원래대로 되돌리고, 진행 블록의 중지는 이 창의 기존 중지 경로로 보낸다', async () => {
  const tasks = EXAMPLES.list_tasks_draft_receipt[1], progress = EXAMPLES.progress[0];
  const chat = chatWith([tasks, progress]); chat.readThrough = REPLY_AT; chat.state = 'running';
  chat.messages.push({ requestId: ACTION, text: '이어서 정리해 줘', at: '2026-12-03T11:42:00.000Z', state: 'running' });
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': { chats: [{ ...listed.chats[0], state: 'running', readThrough: REPLY_AT, attention: null }] },
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => chat,
    'POST /api/holicii/action': () => { throw Object.assign(new Error('RYAN_APP_ACTION_INVALID'), { status: 400 }); },
    'POST /api/holicii/stop': (options) => ({ requestId: options.body.request_id, state: 'stopping' }) });
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const check = () => byTag(w.messages, 'input').find((node) => node.type === 'checkbox');
  const first = check();
  first.checked = true; first.fire('change'); await flush();
  assert.equal(check().checked, false, '서버가 받지 않은 체크는 화면에도 남기지 않는다');
  assert.equal(check().disabled, false);
  assert.ok(w.status.textContent.startsWith('처리하지 못했어요.'));
  const before = w.log.length;
  byTag(w.messages, 'button').find((node) => node.textContent === '중지' && node.className.includes('ab-btn')).click(); await flush();
  const sent = w.log.slice(before).filter((item) => item.method === 'POST');
  assert.deepEqual(sent, [{ path: '/api/holicii/stop', method: 'POST', body: { request_id: ACTION } }]);
});

// ── 버튼이 안 눌리거나 잘못 눌리는 결함(2026-12-04 점검) ──
const SECOND_ACTION = '22222222-3333-4444-8555-666666666666';
const TASKS = { ...EXAMPLES.list_tasks_draft_receipt[1], items: [{ id: 't1', title: '자료 보내기', done: false }, { id: 't2', title: '견적 확인', done: false }] };
const readChat = (blocks) => { const chat = chatWith(blocks); chat.readThrough = REPLY_AT; return chat; };
const readList = { chats: [{ ...listed.chats[0], readThrough: REPLY_AT, attention: null }] };
async function openChat(w, agent = 'holicii') {
  await w.app.check(w.call); w.open.fire('click'); await flush();
  w.nodes[`${agent}-side`].children.find((node) => node.dataset.side === CHAT).click(); await flush();
}

test('홀릭이 창: 직접 입력을 조작 본문에 넣고 확정 거절 뒤에도 글을 보존한다', async () => {
  const block = EXAMPLES.choice[0];
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': { chats: [{ ...listed.chats[0], readThrough: REPLY_AT, attention: null }] },
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => readChat([block]),
    'POST /api/holicii/action': () => { throw Object.assign(new Error('RYAN_APP_VALUES_INVALID'), { status: 400 }); } });
  await openChat(w);
  const input = byClass(w.messages, 'ab-choice-text')[0];
  input.enter('이번 주 입고는 보류');
  button(w.messages, '이대로 진행').click();
  await flush();
  assert.deepEqual(w.log.find((entry) => entry.path === '/api/holicii/action').body,
    { request_id: ACTION, chat_id: CHAT, block_id: 'ch1', action: 'submit', values: { selected: [], text: '이번 주 입고는 보류' } });
  const after = byClass(w.messages, 'ab-choice-text')[0];
  assert.equal(after.value, '이번 주 입고는 보류');
  assert.equal(after.disabled, false);
});

for (const agent of ['holicii', 'beuring']) {
  test(`${agent} 창: 실패 응답의 열린 choice에서 글·복수 선택을 복원하고 재제출 성공 시 답을 표시한다`, async () => {
    const block = { ...EXAMPLES.choice[0], multiple: true, min: 2 };
    let shown = block, attempts = 0;
    const draft = '  이번 주 입고는 보류  ';
    const answer = { selected: ['air'], text: draft.trim() };
    const w = agentWindow({ [`GET /api/${agent}?availability=1`]: { enabled: true },
      [`GET /api/${agent}/health`]: { ok: true, screen: 'ready' },
      [`GET /api/${agent}`]: readList,
      [`GET /api/${agent}/chat?id=${CHAT}&blocks=1`]: () => readChat([shown]),
      [`POST /api/${agent}/action`]: () => {
        attempts++;
        if (attempts === 1) {
          shown = agent === 'holicii' ? { ...block } : { ...block, question: '다시 확인해 주세요.' };
          return { ok: false, block: shown };
        }
        shown = { ...shown, status: 'answered', ...answer };
        return { ok: true, block: shown };
      } }, { agent });
    await openChat(w, agent);
    byClass(w.messages, 'ab-option')[0].click();
    const input = byClass(w.messages, 'ab-choice-text')[0];
    input.enter(draft);
    button(w.messages, '이대로 진행').click();
    assert.equal(input.disabled, true);
    assert.equal(input.value, draft);
    await flush();
    assert.equal(w.status.textContent, '처리되지 않았어요. 카드의 상태를 확인해 주세요.');
    assert.equal(byClass(w.messages, 'ab-title')[0].textContent, shown.question);
    const after = byClass(w.messages, 'ab-choice-text')[0];
    assert.equal(after.value, draft);
    assert.equal(after.disabled, false);
    assert.equal(byClass(w.messages, 'ab-option')[0].attrs['aria-pressed'], 'true');
    after.fire('keydown', { key: 'Enter' });
    await flush();
    const posts = w.log.filter((entry) => entry.path === `/api/${agent}/action`);
    assert.deepEqual(posts.map((entry) => [entry.body.request_id, entry.body.values]), [[ACTION, answer], [SECOND_ACTION, answer]]);
    assert.equal(byClass(w.messages, 'ab-choice-text').length, 0);
    assert.ok(w.messages.textContent.includes(`직접 입력: ${answer.text}`));
  });
}

for (const echo of ['바뀐 블록', '바뀌지 않은 블록']) {
  test(`홀릭이 창: 할 일 A를 체크한 직후 B를 체크하면 B가 새 요청 ID로 나간다(서버가 ${echo}을 돌려준 경우)`, async () => {
    let shown = TASKS;
    const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': readList,
      // 대화 상세는 아직 조작 전 상태다(응답 직후).
      [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => readChat([TASKS]),
      'POST /api/holicii/action': (options) => {
        if (echo === '바뀐 블록') shown = { ...shown, items: shown.items.map((item) => (item.id === options.body.values.item ? { ...item, done: true } : item)) };
        return { chatId: CHAT, requestId: null, state: null, duplicate: false, ok: true, block: shown };
      } });
    await openChat(w);
    const checks = () => byTag(w.messages, 'input').filter((node) => node.type === 'checkbox');
    const first = checks()[0]; first.checked = true; first.fire('change'); await flush();
    const second = checks()[1];
    assert.equal(second.disabled, false, '앞 조작이 끝나면 다시 누를 수 있다');
    second.checked = true; second.fire('change'); await flush();
    const posts = w.log.filter((item) => item.method === 'POST').map((item) => item.body);
    assert.deepEqual(posts, [
      { request_id: ACTION, chat_id: CHAT, block_id: 'tk1', action: 'toggle', values: { item: 't1', done: true } },
      { request_id: SECOND_ACTION, chat_id: CHAT, block_id: 'tk1', action: 'toggle', values: { item: 't2', done: true } }]);
  });
}

test('홀릭이 창: 블록 하나가 바뀌면 그 블록만 다시 그려 열어 둔 탭과 작성 중인 폼이 남는다', async () => {
  const form = EXAMPLES.form[0];
  const tabs = (tasks) => ({ id: 'tabs', type: 'tabs', v: 1, fallback: 'f',
    tabs: [{ id: 'a', label: '가', blocks: [EXAMPLES.table_chart_metric[0]] }, { id: 'b', label: '나', blocks: [tasks] }] });
  let current = TASKS;
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': readList,
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => readChat([tabs(current), form]),
    'POST /api/holicii/action': () => {
      current = { ...TASKS, items: [{ ...TASKS.items[0], done: true }, TASKS.items[1]] };
      return { chatId: CHAT, requestId: null, state: null, duplicate: false, ok: true, block: current };
    } });
  await openChat(w);
  const tab = () => byTag(w.messages, 'button').filter((node) => node.attrs.role === 'tab');
  const second = tab()[1]; second.click();
  const qty = byTag(w.messages, 'input').find((node) => node.type === 'number'); qty.enter('700');
  const check = byTag(w.messages, 'input').find((node) => node.type === 'checkbox');
  check.checked = true; check.fire('change'); await flush();
  assert.ok(w.log.filter((item) => item.path.includes('/chat?')).length >= 2, '조작 뒤 바뀐 대화를 다시 읽었다');
  assert.equal(second.isConnected, true, '탭 블록을 새로 만들지 않는다');
  assert.equal(tab()[1].attrs['aria-selected'], 'true', '둘째 탭에 그대로 있다');
  assert.equal(qty.isConnected, true, '다른 블록(폼)은 그대로 둔다');
  assert.equal(qty.value, '700');
  const checks = byTag(w.messages, 'input').filter((node) => node.type === 'checkbox');
  assert.deepEqual(checks.map((node) => node.checked), [true, false], '바뀐 할 일 블록은 새 상태로 그린다');
  // 블록의 자리가 달라지면(추가·삭제) 전체를 다시 그린다.
  current = { ...current, id: 'tk9' };
  w.timers.at(-1)[0](); await flush();
  assert.equal(second.isConnected, false);
});

test('뷰링이 창: 다른 블록만 갱신하면 제출 뒤 고친 수량이 남고, 전체를 다시 그리면 제출 결과가 복원된다', async () => {
  const form = EXAMPLES.form[0];
  const withQty = (value) => ({ ...form, fields: form.fields.map((field) => field.id === 'qty' ? { ...field, value } : field) });
  let blocks = [form, TASKS];
  const w = agentWindow({ 'GET /api/beuring?availability=1': { enabled: true },
    'GET /api/beuring/health': { ok: true, screen: 'ready' }, 'GET /api/beuring': readList,
    [`GET /api/beuring/chat?id=${CHAT}&blocks=1`]: () => readChat(blocks),
    'POST /api/beuring/action': ({ body }) => ({ ok: true, block: withQty(body.values.qty) }) }, { agent: 'beuring' });
  await openChat(w, 'beuring');
  const qty = () => byTag(w.messages, 'input').find((node) => node.type === 'number');
  qty().enter('700');
  button(w.messages, '보내기').click(); await flush();
  assert.equal(w.log.find((item) => item.path === '/api/beuring/action').body.values.qty, 700);
  assert.equal(qty().value, '700');
  const edited = qty();
  edited.enter('800');

  const updatedTasks = { ...TASKS, items: [{ ...TASKS.items[0], done: true }, TASKS.items[1]] };
  blocks = [form, updatedTasks];
  w.timers.at(-1)[0](); await flush();
  assert.equal(byTag(w.messages, 'input').find((node) => node.type === 'checkbox').checked, true);
  assert.equal(qty().value, '800', '다른 블록이 바뀌어도 제출 뒤 편집한 수량이 남는다');
  assert.equal(qty(), edited);

  blocks = [form, updatedTasks, EXAMPLES.progress[0]];
  w.timers.at(-1)[0](); await flush();
  assert.notEqual(qty(), edited);
  assert.equal(qty().value, '700', '전체를 다시 그리면 아직 상세에 반영되지 않은 제출 결과를 복원한다');

  blocks = [withQty(900), updatedTasks, EXAMPLES.progress[0]];
  w.timers.at(-1)[0](); await flush();
  assert.equal(qty().value, '900', '폼 상세가 바뀌면 서버 값을 그린다');
});

test('홀릭이 창: 전송 중이거나 결과가 불명인 폼은 다른 블록이 바뀌거나 다시 그려져도 잠긴다', async () => {
  let form = EXAMPLES.form[0], tasks = TASKS, tabLabel = '발주', finish;
  const w = agentWindow({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': readList,
    [`GET /api/holicii/chat?id=${CHAT}&blocks=1`]: () => readChat([{ id: 'tabs', type: 'tabs', v: 1, fallback: 'f',
      tabs: [{ id: 'a', label: tabLabel, blocks: [form] }] }, tasks]),
    'POST /api/holicii/action': () => new Promise((resolve) => { finish = resolve; }) });
  await openChat(w);
  const submit = () => button(w.messages, '보내기');
  submit().click(); await flush();
  assert.ok(w.messages.textContent.includes('보내는 중…'));
  const sending = submit();
  tasks = { ...tasks, title: '전송 중 갱신한 할 일' };
  w.timers.at(-1)[0](); await flush();
  assert.equal(submit(), sending);
  assert.equal(submit().disabled, true);

  form = { ...form, title: '갱신한 발주 정보' };
  w.timers.at(-1)[0](); await flush();
  assert.notEqual(submit(), sending);
  assert.equal(submit().disabled, true, '전송 중인 폼을 다시 그리면 잠금을 복원한다');

  finish({}); await flush();
  assert.ok(button(w.messages, '다시 시도'));
  const uncertain = submit();
  tasks = { ...tasks, title: '결과 불명 뒤 갱신한 할 일' };
  w.timers.at(-1)[0](); await flush();
  assert.equal(submit(), uncertain);
  assert.equal(submit().disabled, true);

  tabLabel = '발주 정보';
  w.timers.at(-1)[0](); await flush();
  assert.notEqual(submit(), uncertain);
  assert.equal(submit().disabled, true, '탭을 다시 그리면 그 안의 폼 잠금도 복원한다');
});

test('승인: 버튼 없는 대기(판정 확인 중)는 빈 줄 대신 "결과를 확인하는 중"을 보여 준다', () => {
  const { box } = draw([{ ...EXAMPLES.approval[0], actions: [] }, { ...EXAMPLES.approval[0], id: 'ap2', actions: undefined }, EXAMPLES.approval[0]]);
  for (const node of box.children.slice(0, 2)) {
    assert.equal(byClass(node, 'ab-state')[0].textContent, '결과를 확인하는 중');
    assert.equal(byTag(node, 'button').length, 0);
  }
  assert.equal(byClass(box.children[2], 'ab-state').length, 0);
  assert.ok(button(box.children[2], '승인'));
});
