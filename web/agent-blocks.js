// 에이전트 공통 블록 v1(규격 원본: agent-ui-blocks README·schema.json·blocks_validate.py, 원본 커밋 33695a4)을 하던일 화면 부품으로 그린다.
// 에이전트는 "무엇을 보여 줄지"만 보내고 모양은 이 파일과 agent-blocks.css(하던일 DESIGN.md 토큰)가 정한다.
// 특정 에이전트 창을 가정하지 않는다: AgentBlocks.render(blocks, { onAction, disabled }) → DOM 노드.
//
// 조작은 onAction({ blockId, action, values })로만 나간다. 누르면 그 블록의 조작을 잠그고, 호출자는 서버가 돌려준
// 블록으로 AgentBlocks.update(node, block)을 부르거나(다시 그림) 보내지 못했으면 AgentBlocks.unlock(node, blockId)로 푼다.
//
// 조작 이름과 values 모양은 규격 README "조작별 values 모양"과 같다:
//   approval·draft        action = 누른 actions[].id
//   list 줄 버튼          action = items[].actions[].id, values = { item: items[].id }
//   table 줄 버튼         action = row_actions[].id,     values = { row: 줄 번호(0부터) }
//   choice                action = "submit",  values = { selected: [options[].id, …], text? } (직접 입력은 free_text가 true일 때만)
//   form                  action = "submit",  values = { <fields[].id>: 값 }  (숫자·슬라이더는 number, 체크는 boolean, 빈 선택 칸은 뺌)
//   progress              action = "stop"  (v1 서버는 받지 않는다: 화면이 자기 중지 경로로 잇는다)
//   tasks                 action = "toggle",  values = { item: items[].id, done }
//
// 화면 전용 확장(x_ 접두어): 규격·서버 검증기에는 없는 필드라 에이전트가 보내는 블록에는 쓰지 않는다. 화면이 자기 데이터를
// 블록으로 바꿔 그릴 때(원이 창의 추천 답장·맡긴 일 결정 답장)만 쓴다.
//   choice.x_instant: true  선택지를 누르면 곧바로 "submit"(values.selected = [그 id])을 내보낸다. 제출 버튼·고른 표시가 없고
//                           블록을 잠그지 않는다(같은 선택지를 다시 누를 수 있다. 중복 전송은 호출자가 지금처럼 막는다).
//   choice.x_chips: true    하나만 고르는 선택지도 알약 가로 줄로 둔다.
//   x_plain: true           카드 테두리·바탕·머리줄 없이 내용만 둔다(이미 다른 카드나 대화 흐름 안에 놓일 때). 제목·질문은 읽어 주는 이름으로만 쓴다.
//
// 글은 모두 textContent로 넣는다(서버 값을 HTML로 해석하지 않는다). 주소는 https만 쓴다.
(() => {
  "use strict";
  const VERSION = 1;
  const SVG = "http://www.w3.org/2000/svg";
  const numberFormat = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 2 });
  const percentFormat = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 1 });
  const clockFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "numeric", minute: "2-digit", hour12: true });
  const dayParts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
  let serial = 0;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }
  function svg(tag, attrs) {
    const node = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
    return node;
  }
  const str = (value) => (typeof value === "string" ? value : "");
  const list = (value) => (Array.isArray(value) ? value : []);
  const httpsUrl = (value) => (typeof value === "string" && /^https:\/\/[^\s/?#]+/i.test(value) ? value : "");

  // ── 표기 통일(규격 '지킬 것' 4): 값과 형식을 따로 받아 화면이 표기를 정한다 ──
  // 단위가 통화 기호($·¥·₩·€·£, A$ 같은 접두 포함)면 앞에, 그 밖(원·만원·개·%)은 뒤에 붙인다.
  function withUnit(text, unit) {
    if (!unit) return text;
    if (/^[A-Za-z]{0,3}[$¥₩€£]$/.test(unit)) return text.startsWith("-") || text.startsWith("+") ? text[0] + unit + text.slice(1) : unit + text;
    return text + unit;
  }
  function dateText(value) {
    const text = String(value);
    const day = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
    let year, month, date, clock = "";
    if (day) [, year, month, date] = day;
    else {
      const ms = Date.parse(text);
      if (!Number.isFinite(ms) || !/^\d{4}-\d{2}-\d{2}T/.test(text)) return text;
      [year, month, date] = dayParts.format(new Date(ms)).split("-");
      clock = " " + clockFormat.format(new Date(ms));
    }
    const thisYear = dayParts.format(new Date()).slice(0, 4);
    return `${year === thisYear ? "" : `${year}년 `}${Number(month)}월 ${Number(date)}일${clock}`;
  }
  // percent·delta 값은 비율이다(0.08 → 8%). delta에 단위가 있으면 비율이 아니라 그 단위의 증감으로 본다.
  function formatValue(value, format, unit) {
    if (value == null || value === "") return "–";
    const numeric = typeof value === "number" && Number.isFinite(value);
    if (format === "date") return dateText(value);
    if (!numeric || !format || format === "text") return withUnit(typeof value === "number" ? numberFormat.format(value) : String(value), numeric ? unit : "");
    if (format === "percent") return percentFormat.format(value * 100) + "%";
    if (format === "delta") {
      const sign = value > 0 ? "+" : value < 0 ? "-" : "";
      return unit ? withUnit(sign + numberFormat.format(Math.abs(value)), unit) : `${sign}${percentFormat.format(Math.abs(value) * 100)}%`;
    }
    return withUnit(numberFormat.format(value), unit);  // number·currency
  }

  // ── 공통 조각 ──
  function stateLine(tone, text) {
    const line = el("p", `ab-state ab-${tone}`);
    const dot = el("span", "ab-dot"); dot.setAttribute("aria-hidden", "true");
    line.append(dot, el("span", "", text));
    return line;
  }
  function rows(items) {
    const box = el("dl", "ab-kv");
    for (const row of list(items)) box.append(el("dt", "", str(row?.label)), el("dd", "", str(row?.value)));
    return box;
  }
  function details(text, label) {
    const box = el("details", "ab-detail");
    box.append(el("summary", "", label), el("pre", "", text));
    return box;
  }
  function head(parts, kind, title) {
    if (kind) parts.push(el("span", "ab-kind", kind));
    if (title) parts.push(el("h3", "ab-title", title));
  }
  function button(view, label, style, onClick, small) {
    const node = el("button", `ab-btn${style === "primary" ? " ab-primary" : style === "danger" ? " ab-danger" : ""}${small ? " ab-small" : ""}`, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    view.controls.push(node);
    return node;
  }
  // 조작을 내보낸다: 확인 문구가 있으면 먼저 묻고, 그 블록을 잠근 뒤 호출자에게 넘긴다.
  function emit(view, action, values, confirmText, hold = true) {
    if (view.locked || view.ctx.disabled || typeof view.ctx.onAction !== "function") return;
    if (confirmText && !globalThis.confirm?.(confirmText)) return;
    if (hold) setLocked(view, true);
    view.ctx.onAction({ blockId: view.block.id, action, values: values || {} });
  }
  function setLocked(view, locked) {
    view.locked = locked;
    for (const control of view.controls) control.disabled = locked || view.ctx.disabled || control.abOff === true;
    if (view.node.dataset) { if (locked) view.node.dataset.busy = "1"; else delete view.node.dataset.busy; }
  }
  function actionRow(view, actions, values) {
    const box = el("div", "ab-actions");
    for (const action of list(actions)) {
      if (!action || typeof action.id !== "string") continue;
      box.append(button(view, str(action.label) || action.id, action.style, () => emit(view, action.id, values, str(action.confirm))));
    }
    return box;
  }

  // ── 블록별 그리기: 각 함수는 블록 안에 넣을 노드 목록을 돌려준다 ──
  const DRAW = {
    approval(view, block) {
      const parts = [];
      const kind = ["변경 승인 요청" + (Number.isInteger(block.number) ? ` #${block.number}` : ""), str(block.module)].filter(Boolean).join(" · ");
      head(parts, kind, str(block.title));
      if (block.summary) parts.push(el("p", "ab-text", block.summary));
      if (list(block.rows).length) parts.push(rows(block.rows));
      if (block.detail) parts.push(details(block.detail, "실제로 보낼 요청 보기"));
      const result = str(block.result), tail = (text) => (result ? `${text} · ${result}` : text);
      const status = block.status;
      if (status === "pending") {
        // 버튼이 없는 대기(누른 뒤 판정을 확인하는 동안)는 빈 줄 대신 지금 상태를 말한다.
        if (list(block.actions).some((action) => action && typeof action.id === "string")) parts.push(actionRow(view, block.actions));
        else parts.push(stateLine("off", "결과를 확인하는 중"));
        const until = block.expires_at ? dateText(block.expires_at) : "";
        if (until && until !== block.expires_at) parts.push(el("p", "ab-fine", `${until}까지 승인하지 않으면 만료됩니다.`));
      } else if (status === "approved" || status === "running") parts.push(stateLine("run", tail("승인됨 · 실행 중")));
      else if (status === "done") parts.push(stateLine("ok", tail("완료")));
      else if (status === "rejected") parts.push(stateLine("off", result ? `취소함 · ${result}` : "취소함 · 변경하지 않았습니다"));
      else if (status === "expired") parts.push(stateLine("off", "만료됨 · 실행하지 않았습니다"));
      else if (status === "superseded") parts.push(stateLine("off", "새 요청으로 대체됨 · 이 요청은 실행하지 않습니다"));
      else if (status === "failed") parts.push(stateLine("fail", tail("실패")));
      else parts.push(stateLine("warn", result || "지금은 처리할 수 없어요"));
      return parts;
    },
    receipt(view, block) {
      const parts = [block.state === "ok" ? stateLine("ok", "실행 완료") : block.state === "fail" ? stateLine("fail", "실행 실패")
        : stateLine("warn", "결과 확인 필요")];
      if (block.title) parts.push(el("h3", "ab-title", block.title));
      if (list(block.rows).length) parts.push(rows(block.rows));
      if (block.note) parts.push(el("p", "ab-fine", block.note));
      if (block.detail) parts.push(details(block.detail, "기술 상세 보기"));
      return parts;
    },
    draft(view, block) {
      const parts = [];
      const channel = { mail: "메일", slack: "Slack", kakao: "카카오톡", sms: "문자" }[block.channel] || "";
      head(parts, [str(block.title) || "보내기 전 확인", channel].filter(Boolean).join(" · "), "");
      const meta = [];
      if (block.to) meta.push({ label: "받는 사람", value: block.to });
      if (block.subject) meta.push({ label: "제목", value: block.subject });
      if (meta.length) parts.push(rows(meta));
      parts.push(el("p", "ab-quote", str(block.body)));
      if (block.detail) parts.push(details(block.detail, "실제로 보낼 요청 보기"));
      const result = str(block.result), status = block.status;
      if (status === "pending") parts.push(actionRow(view, block.actions));
      else if (status === "sent") parts.push(stateLine("ok", result ? `보냈습니다 · ${result}` : "보냈습니다"));
      else if (status === "discarded") parts.push(stateLine("off", "버렸습니다 · 보내지 않았습니다"));
      else if (status === "failed") parts.push(stateLine("fail", result ? `보내지 못했습니다 · ${result}` : "보내지 못했습니다"));
      else parts.push(stateLine("off", "만료됨 · 보내지 않았습니다"));
      return parts;
    },
    choice(view, block, draft) {
      const parts = [], options = list(block.options).filter((item) => item && typeof item.id === "string");
      const instant = block.x_instant === true, plain = block.x_plain === true;
      if (!plain) head(parts, str(block.title) || "결정 요청", str(block.question));
      const labelOf = (id) => str(options.find((item) => item.id === id)?.label) || id;
      if (block.status !== "open") {
        const picked = list(block.selected).map(labelOf).join(", ");
        const text = str(block.text);
        const answer = ["선택함", picked, text && `직접 입력: ${text}`].filter(Boolean).join(" · ");
        parts.push(block.status === "answered" ? stateLine("ok", answer) : stateLine("off", "만료됨 · 선택하지 않았습니다"));
        return parts;
      }
      const multiple = block.multiple === true;
      const least = multiple ? Math.max(1, Number.isInteger(block.min) ? block.min : 1) : 1;
      const most = multiple ? (Number.isInteger(block.max) ? block.max : options.length) : 1;
      const nodes = new Map(), box = el("div", multiple || block.x_chips === true ? "ab-options ab-chips" : "ab-options");
      box.setAttribute("role", "group"); box.setAttribute("aria-label", str(block.question) || str(block.title) || "선택지");
      const count = el("p", "ab-fine"); count.setAttribute("role", "status");
      const direct = !instant && block.free_text === true ? el("input", "ab-input ab-choice-text") : null;
      const error = direct && el("p", "ab-error");
      // API에서 허용하는 앞뒤 공백만 덜어낸다. 탭·줄바꿈은 별도로 검사한다.
      const directText = () => direct ? direct.value.replace(/^\p{Zs}+|\p{Zs}+$/gu, "") : "";
      if (direct && draft) direct.value = draft.text;
      const selected = direct && draft ? draft.selected : block.selected;
      const picked = new Set(list(selected).filter((id) => options.some((item) => item.id === id)));
      if (direct && draft && !multiple && directText()) picked.clear();
      const submit = instant ? null : button(view, str(block.submit_label) || "이대로 진행", "primary", () => {
        const values = { selected: options.filter((item) => picked.has(item.id)).map((item) => item.id) };
        const text = directText();
        if (text) values.text = text;
        emit(view, "submit", values);
      });
      function sync() {
        if (instant) return;
        const text = directText(), minimum = text ? 0 : least;
        let problem = "";
        if (direct) {
          if (/[\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/u.test(direct.value)) problem = "직접 입력은 줄바꿈이나 제어 문자 없이 적어 주세요.";
          else if ([...text].length > 500) problem = "직접 입력은 500자까지 보낼 수 있어요.";
          direct.setAttribute("aria-invalid", String(!!problem));
          error.textContent = problem;
          error.hidden = !problem;
        }
        for (const [id, node] of nodes) node.setAttribute("aria-pressed", picked.has(id) ? "true" : "false");
        submit.abOff = !!problem || picked.size < minimum || picked.size > most;
        submit.disabled = submit.abOff || view.locked || view.ctx.disabled;
        count.textContent = !multiple ? "" : picked.size > most ? `${picked.size}개 선택 · ${most}개까지 고를 수 있어요`
          : picked.size < minimum && minimum > 1 ? `${picked.size}개 선택 · ${minimum}개 이상 골라 주세요` : `${picked.size}개 선택`;
        count.hidden = !multiple;
      }
      for (const option of options) {
        const node = el("button", "ab-option"); node.type = "button";
        const name = el("b", "", str(option.label));
        if (option.recommended === true) name.append(el("em", "ab-badge", "추천"));
        node.append(name);
        if (option.effect) node.append(el("span", "ab-effect", option.effect));
        node.addEventListener("click", () => {
          if (instant) { emit(view, "submit", { selected: [option.id] }, "", false); return; }
          if (multiple) { if (picked.has(option.id)) picked.delete(option.id); else picked.add(option.id); }
          else { if (direct) direct.value = ""; picked.clear(); picked.add(option.id); }
          sync();
        });
        view.controls.push(node); nodes.set(option.id, node); box.append(node);
      }
      if (block.searchable === true) {
        const field = el("label", "ab-field"), input = el("input", "ab-input");
        input.type = "search"; input.placeholder = "찾기"; input.setAttribute("aria-label", "선택지 찾기");
        const none = el("p", "ab-fine", "찾는 선택지가 없어요."); none.hidden = true;
        input.addEventListener("input", () => {
          const word = String(input.value || "").trim().toLowerCase(); let shown = 0;
          for (const option of options) {
            const hit = !word || `${str(option.label)} ${str(option.effect)}`.toLowerCase().includes(word);
            nodes.get(option.id).hidden = !hit; shown += hit ? 1 : 0;
          }
          none.hidden = shown > 0;
        });
        view.controls.push(input); field.append(input); parts.push(field, box, none);
      } else parts.push(box);
      if (instant) return parts;
      if (direct) {
        direct.type = "text";
        direct.placeholder = "직접 입력";
        direct.setAttribute("aria-label", "직접 입력");
        error.id = `ab-choice-error-${++serial}`;
        error.setAttribute("role", "alert");
        direct.setAttribute("aria-describedby", error.id);
        direct.addEventListener("input", () => {
          if (!multiple && directText()) picked.clear();
          sync();
        });
        direct.addEventListener("keydown", (event) => {
          if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
          event.preventDefault();
          submit.click();
        });
        view.controls.push(direct);
        parts.push(direct, error);
        view.choiceDraft = () => direct.value ? { text: direct.value, selected: [...picked] } : null;
      }
      const acts = el("div", "ab-actions"); acts.append(submit);
      parts.push(count, acts);
      sync();
      return parts;
    },
    form(view, block) {
      const parts = [], fields = list(block.fields).filter((item) => item && typeof item.id === "string");
      head(parts, "입력 요청", str(block.title));
      if (block.status !== "open") {
        const values = block.values && typeof block.values === "object" ? block.values : {};
        const summary = fields.filter((field) => values[field.id] != null && values[field.id] !== "").map((field) => fieldText(field, values[field.id])).join(", ");
        parts.push(block.status === "submitted" ? stateLine("ok", summary ? `보냄 · ${summary}` : "보냄") : stateLine("off", "만료됨 · 보내지 않았습니다"));
        return parts;
      }
      const box = el("div", "ab-form"), inputs = [];
      const submit = button(view, str(block.submit_label) || "보내기", "primary", () => {
        const values = {};
        for (const item of inputs) { const value = item.read(); if (value !== undefined) values[item.field.id] = value; }
        emit(view, "submit", values);
      });
      function sync() {
        let ok = true;
        for (const item of inputs) {
          const error = fieldError(item.field, item.read());
          if (error) ok = false;
          const shown = error && item.touched ? error : "";
          item.error.textContent = shown; item.error.hidden = !shown;
          item.input.setAttribute("aria-invalid", shown ? "true" : "false");
        }
        submit.abOff = !ok;
        submit.disabled = !ok || view.locked || view.ctx.disabled;
      }
      for (const field of fields) {
        const item = fieldInput(field, `ab-${++serial}`);
        // 처음부터 들어 있는 값이 규칙에 어긋나면 바로 알려 주고, 빈 필수 칸은 손댄 뒤에 알린다.
        item.touched = field.kind !== "checkbox" && item.read() !== undefined;
        const onChange = () => { item.touched = true; item.sync?.(); sync(); };
        item.input.addEventListener("input", onChange); item.input.addEventListener("change", onChange);
        view.controls.push(item.input); inputs.push(item); box.append(item.node);
      }
      const acts = el("div", "ab-actions"); acts.append(submit);
      parts.push(box, acts);
      sync();
      return parts;
    },
    progress(view, block) {
      const parts = [], steps = list(block.steps);
      head(parts, block.status === "tracking" ? "상태 추적" : "진행 상황", str(block.title));
      const box = el("ol", "ab-steps");
      const stateName = { done: "완료", now: "진행 중", todo: "대기", error: "오류" };
      // 끝났거나 멈춘 진행에서는 현재 단계의 도는 표시를 멈춘다.
      const live = block.status === "running" || block.status === "tracking";
      for (const step of steps) {
        const state = stateName[step?.state] ? step.state : "todo";
        const item = el("li", `ab-step ab-step-${state}${state === "now" && !live ? " ab-step-held" : ""}`);
        item.append(el("span", "ab-step-label", str(step?.label)), el("span", "ab-sr", ` (${stateName[state]})`));
        if (step?.note) item.append(el("span", "ab-fine", step.note));
        if (state === "now") item.setAttribute("aria-current", "step");
        box.append(item);
      }
      parts.push(box);
      const at = Math.min(steps.length, steps.filter((step) => step?.state === "done").length + 1);
      if (block.eta) parts.push(el("p", "ab-fine", block.eta));
      if (block.status === "running") {
        if (block.can_stop === true) { const acts = el("div", "ab-actions"); acts.append(button(view, "중지", "default", () => emit(view, "stop", {}))); parts.push(acts); }
        parts.push(el("p", "ab-fine", `${at}/${steps.length} 단계`));
      } else if (block.status === "done") parts.push(stateLine("ok", "완료"));
      else if (block.status === "stopped") parts.push(stateLine("off", "중지함 · 여기까지의 결과는 남아 있습니다"));
      else if (block.status === "failed") parts.push(stateLine("fail", "실패 · 끝까지 진행하지 못했습니다"));
      return parts;
    },
    table(view, block) {
      const parts = [], columns = list(block.columns).filter((item) => item && typeof item.key === "string");
      head(parts, str(block.title), "");
      const actions = list(block.row_actions).filter((item) => item && typeof item.id === "string");
      const wrap = el("div", "ab-table-wrap"), table = el("table", "ab-table");
      wrap.tabIndex = 0; wrap.setAttribute("role", "region"); wrap.setAttribute("aria-label", str(block.title) || "표");
      const headRow = el("tr");
      const alignOf = (column) => (["left", "right", "center"].includes(column.align) ? column.align
        : ["number", "currency", "percent", "delta"].includes(column.format) ? "right" : "left");
      for (const column of columns) {
        const cell = el("th", `ab-${alignOf(column)}`, str(column.label)); cell.setAttribute("scope", "col");
        headRow.append(cell);
      }
      if (actions.length) { const cell = el("th", "ab-right"); cell.append(el("span", "ab-sr", "행동")); headRow.append(cell); }
      const thead = el("thead"), tbody = el("tbody");
      thead.append(headRow);
      list(block.rows).forEach((row, index) => {
        const line = el("tr");
        for (const column of columns) {
          const value = row && typeof row === "object" ? row[column.key] : null;
          const cell = el("td", `ab-${alignOf(column)}`, formatValue(value, column.format, str(column.unit)));
          if (column.format === "delta" && typeof value === "number" && value) cell.className += value > 0 ? " ab-up" : " ab-down";
          line.append(cell);
        }
        if (actions.length) {
          const cell = el("td", "ab-right ab-row-actions");
          for (const action of actions) cell.append(button(view, str(action.label) || action.id, action.style, () => emit(view, action.id, { row: index }, str(action.confirm)), true));
          line.append(cell);
        }
        tbody.append(line);
      });
      table.append(thead, tbody); wrap.append(table); parts.push(wrap);
      if (!list(block.rows).length) parts.push(el("p", "ab-fine", "표시할 줄이 없어요."));
      if (block.note) parts.push(el("p", "ab-fine", block.note));
      return parts;
    },
    chart(view, block) {
      const parts = [];
      head(parts, str(block.title), "");
      const labels = list(block.labels).map(String), unit = str(block.unit);
      const series = list(block.series).filter((item) => item && Array.isArray(item.values))
        .map((item) => ({ name: str(item.name), values: labels.map((_, index) => (Number.isFinite(item.values[index]) ? item.values[index] : 0)) }));
      const show = (value) => formatValue(value, "number", unit);
      const kindName = { bar: "막대 그래프", line: "선 그래프", area: "면적 그래프", pie: "원 그래프" }[block.kind] || "그래프";
      const spoken = series.slice(0, 3).map((item) => `${item.name ? `${item.name}: ` : ""}${labels.map((label, index) => `${label} ${show(item.values[index])}`).join(", ")}`).join(" / ");
      const figure = el("div", `ab-chart ab-chart-${block.kind}`);
      figure.setAttribute("role", "img"); figure.setAttribute("aria-label", `${str(block.title) || "차트"} ${kindName}. ${spoken}`);
      if (!series.length || !labels.length) figure.append(el("p", "ab-fine", "표시할 값이 없어요."));
      else if (block.kind === "pie") drawPie(figure, labels, series[0].values, show);
      else if (block.kind === "line" || block.kind === "area") drawLine(figure, labels, series, show, block.kind === "area");
      else drawBars(figure, labels, series, show);
      parts.push(figure);
      if (series.length > 1 && block.kind !== "pie") parts.push(legend(series.map((item, index) => [index, item.name || `계열 ${index + 1}`])));
      if (block.note) parts.push(el("p", "ab-fine", block.note));
      return parts;
    },
    metric(view, block) {
      const parts = [], items = list(block.items).filter(Boolean);
      head(parts, str(block.title), "");
      const delta = (item) => {
        if (!item.delta) return null;
        const tone = item.good === true ? "ok" : item.good === false ? "fail" : "off";
        const arrow = item.trend === "up" ? "▲ " : item.trend === "down" ? "▼ " : "";
        const node = el("span", `ab-delta ab-${tone}`, arrow + item.delta);
        if (arrow) node.setAttribute("aria-label", `${item.delta} ${item.trend === "up" ? "상승" : "하락"}`);
        return node;
      };
      const primary = items.find((item) => item.primary === true);
      if (primary) {
        const lead = el("div", "ab-metric-lead");
        if (str(primary.label) && str(primary.label) !== str(block.title)) lead.append(el("span", "ab-fine", primary.label));
        lead.append(el("p", "ab-big", str(primary.value)));
        const change = delta(primary); if (change) lead.append(change);
        parts.push(lead);
      }
      const rest = items.filter((item) => item !== primary);
      if (rest.length) {
        const grid = el("div", "ab-metrics");
        for (const item of rest) {
          const cell = el("div", "ab-metric");
          cell.append(el("span", "ab-fine", str(item.label)), el("b", "", str(item.value)));
          const change = delta(item); if (change) cell.append(change);
          grid.append(cell);
        }
        parts.push(grid);
      }
      if (block.note) parts.push(el("p", "ab-fine", block.note));
      return parts;
    },
    list(view, block) {
      const parts = [], box = el("ul", "ab-rows");
      head(parts, str(block.title), "");
      for (const item of list(block.items)) {
        if (!item || typeof item.id !== "string") continue;
        const line = el("li", "ab-row"), text = el("span", "ab-row-text"), url = httpsUrl(item.url);
        if (url) {
          const link = el("a", "ab-row-title", str(item.title));
          link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
          text.append(link);
        } else text.append(el("b", "ab-row-title", str(item.title)));
        if (item.subtitle) text.append(el("span", "ab-fine", item.subtitle));
        if (item.meta) text.append(el("span", "ab-fine ab-meta", item.meta));
        line.append(text);
        const actions = list(item.actions).filter((action) => action && typeof action.id === "string");
        if (actions.length) {
          const acts = el("span", "ab-row-actions");
          for (const action of actions) {
            const node = button(view, str(action.label) || action.id, action.style, () => emit(view, action.id, { item: item.id }, str(action.confirm)), true);
            node.setAttribute("aria-label", `${str(action.label) || action.id}: ${str(item.title)}`);
            acts.append(node);
          }
          line.append(acts);
        }
        box.append(line);
      }
      parts.push(box);
      return parts;
    },
    tasks(view, block) {
      const parts = [], box = el("ul", "ab-tasks");
      head(parts, str(block.title) || "할 일", "");
      for (const item of list(block.items)) {
        if (!item || typeof item.id !== "string") continue;
        const line = el("li", "ab-task-line"), label = el("label", "ab-task"), check = el("input", "ab-check"), text = el("span", "ab-task-text");
        check.type = "checkbox"; check.checked = item.done === true;
        check.addEventListener("change", () => emit(view, "toggle", { item: item.id, done: check.checked === true }));
        view.controls.push(check);
        text.append(el("b", "", str(item.title)));
        if (item.note) text.append(el("span", "ab-fine", item.note));
        label.append(check, text); line.append(label);
        if (item.done === true) line.dataset.done = "1";
        // 기한은 보여 주기만 한다(규격 v1의 조작은 완료 표시뿐이다).
        if (item.due) line.append(el("span", "ab-fine ab-due-text", `기한 ${dateText(item.due)}`));
        box.append(line);
      }
      parts.push(box);
      return parts;
    },
    tabs(view, block) {
      const parts = [], tabs = list(block.tabs).filter((item) => item && typeof item.id === "string" && Array.isArray(item.blocks));
      head(parts, str(block.title), "");
      const bar = el("div", "ab-tabs"), buttons = [], panels = [], base = `ab-${++serial}`;
      bar.setAttribute("role", "tablist"); if (block.title) bar.setAttribute("aria-label", block.title);
      function select(index, focus) {
        buttons.forEach((node, at) => {
          node.setAttribute("aria-selected", at === index ? "true" : "false"); node.tabIndex = at === index ? 0 : -1;
          panels[at].hidden = at !== index;
        });
        if (focus) buttons[index].focus?.();
      }
      tabs.forEach((tab, index) => {
        // 탭 단추는 조작을 내보내지 않으므로 블록이 잠겨도 눌린다(내용만 바꿔 본다).
        const node = el("button", "ab-tab", str(tab.label)); node.type = "button";
        node.id = `${base}-t${index}`; node.setAttribute("role", "tab"); node.setAttribute("aria-controls", `${base}-p${index}`);
        node.addEventListener("click", () => select(index, false));
        node.addEventListener("keydown", (event) => {
          const move = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
          const next = move ? (index + move + tabs.length) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
          if (next < 0) return;
          event.preventDefault?.(); select(next, true);
        });
        const panel = el("div", "ab-panel"); panel.id = `${base}-p${index}`;
        panel.setAttribute("role", "tabpanel"); panel.setAttribute("aria-labelledby", node.id);
        // 탭 안의 블록은 한 번만 만들어 두고 보이기만 바꾼다(다른 탭에 다녀와도 고른 값이 남는다).
        for (const inner of tab.blocks) { const child = blockNode(inner, view.ctx); if (child) panel.append(child); }
        buttons.push(node); panels.push(panel); bar.append(node);
      });
      parts.push(bar, ...panels);
      if (tabs.length) select(0, false);
      return parts;
    },
    media(view, block) {
      const parts = [], url = httpsUrl(block.url), alt = str(block.alt);
      head(parts, str(block.title), "");
      const frame = el("div", "ab-media");
      // 주소가 https가 아니거나 화면 보안 정책(CSP)이 막아 불러오지 못하면 설명 글과 원본 링크로 대신한다.
      function fallback() {
        const note = el("p", "ab-fine", alt || "미디어를 표시하지 못했어요.");
        if (!url) return frame.replaceChildren(note);
        const link = el("a", "ab-link", "원본 열기"); link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
        frame.replaceChildren(note, link);
      }
      if (!url || !["image", "video", "audio"].includes(block.kind)) fallback();
      else {
        const node = el(block.kind === "image" ? "img" : block.kind);
        if (block.kind === "image") { node.alt = alt; node.loading = "lazy"; node.decoding = "async"; }
        else { node.controls = true; node.preload = "metadata"; node.setAttribute("aria-label", alt); }
        node.addEventListener("error", fallback);
        node.src = url;
        frame.append(node);
      }
      parts.push(frame);
      if (block.caption) parts.push(el("p", "ab-fine", block.caption));
      return parts;
    },
  };

  // ── 폼 칸 ──
  function fieldText(field, value) {
    if (field.kind === "checkbox") return `${str(field.label)} ${value === true ? "예" : "아니오"}`;
    if (field.kind === "select") return str(list(field.options).find((item) => item?.id === value)?.label) || String(value);
    if (field.kind === "date" || field.kind === "datetime") return dateText(value);
    return formatValue(value, typeof value === "number" ? "number" : "text", str(field.unit));
  }
  function fieldInput(field, id) {
    const kind = field.kind, node = el("div", "ab-field-box"), label = el("label", "ab-field"), error = el("p", "ab-error");
    const range = Number.isFinite(field.min) && Number.isFinite(field.max) && ["number", "slider"].includes(kind)
      ? `(${formatValue(field.min, "number", "")}~${formatValue(field.max, "number", str(field.unit))})` : "";
    const caption = el("span", "ab-label", `${str(field.label)}${range && kind === "number" ? range : field.unit && kind === "number" ? `(${field.unit})` : ""}`);
    if (field.required === true) { caption.append(el("span", "ab-sr", " (필수)")); const mark = el("span", "ab-required", " *"); mark.setAttribute("aria-hidden", "true"); caption.append(mark); }
    let input, read, sync = null, shown = null;
    const initial = field.value;
    if (kind === "longtext") {
      input = el("textarea", "ab-input ab-textarea"); input.rows = 3; input.value = initial == null ? "" : String(initial);
      read = () => (String(input.value) === "" ? undefined : String(input.value));
    } else if (kind === "select") {
      input = el("select", "ab-input");
      const options = list(field.options).filter((item) => item && typeof item.id === "string");
      if (!options.some((item) => item.id === initial)) { const empty = el("option", "", "선택해 주세요"); empty.value = ""; input.append(empty); }
      for (const option of options) { const item = el("option", "", str(option.label)); item.value = option.id; input.append(item); }
      input.value = options.some((item) => item.id === initial) ? initial : "";
      read = () => (String(input.value) === "" ? undefined : String(input.value));
    } else if (kind === "checkbox") {
      input = el("input", "ab-check"); input.type = "checkbox"; input.checked = initial === true;
      read = () => input.checked === true;
      label.className = "ab-field ab-field-check";
    } else if (kind === "slider") {
      input = el("input", "ab-range"); input.type = "range";
      const low = Number.isFinite(field.min) ? field.min : 0, high = Number.isFinite(field.max) ? field.max : 100;
      input.min = String(low); input.max = String(high); input.step = String(Number.isFinite(field.step) && field.step > 0 ? field.step : 1);
      input.value = String(Number.isFinite(initial) ? initial : low);
      read = () => { const value = Number(input.value); return Number.isFinite(value) ? value : undefined; };
      const out = el("output", "ab-big ab-slider-value");
      sync = () => { out.textContent = formatValue(read(), "number", str(field.unit)); };
      sync(); shown = out;
    } else {
      input = el("input", "ab-input");
      input.type = { number: "number", date: "date", time: "time", datetime: "datetime-local" }[kind] || "text";
      if (kind === "number") {
        input.setAttribute("inputmode", "decimal");
        if (Number.isFinite(field.min)) input.min = String(field.min);
        if (Number.isFinite(field.max)) input.max = String(field.max);
        input.step = Number.isFinite(field.step) && field.step > 0 ? String(field.step) : "any";
      }
      if (Number.isInteger(field.max_length) && kind === "text") input.maxLength = Math.max(field.max_length, 1) * 4;  // 넘치면 오류 문구로 알린다(조용히 자르지 않는다)
      input.value = initial == null ? "" : String(initial);
      // 숫자 칸에 숫자가 아닌 글이 있으면 NaN으로 읽어 오류로 알린다.
      read = kind === "number" ? () => (String(input.value).trim() === "" ? undefined : Number(input.value))
        : () => (String(input.value) === "" ? undefined : String(input.value));
    }
    if (field.placeholder && "placeholder" in input) input.placeholder = field.placeholder;
    input.id = id; error.id = `${id}-e`; error.hidden = true; error.setAttribute("role", "alert");
    const described = [error.id];
    if (kind === "checkbox") label.append(input, caption); else if (shown) label.append(caption, shown, input); else label.append(caption, input);
    node.append(label);
    if (kind === "slider" && range) node.append(el("p", "ab-fine", `고를 수 있는 범위 ${range.slice(1, -1)}`));
    if (field.hint) { const hint = el("p", "ab-fine", field.hint); hint.id = `${id}-h`; described.push(hint.id); node.append(hint); }
    input.setAttribute("aria-describedby", described.join(" "));
    if (field.required === true) input.setAttribute("aria-required", "true");
    node.append(error);
    return { field, node, input, error, read, sync, touched: false };
  }
  // 규칙을 어기면 오류 문구를, 맞으면 ""를 돌려준다. 블록이 보낸 error 문구는 형식(pattern) 오류에 쓴다.
  function fieldError(field, value) {
    const unit = str(field.unit), kind = field.kind;
    if (kind === "checkbox") return field.required === true && value !== true ? "확인란을 선택해 주세요." : "";
    if (value === undefined) return field.required === true ? "꼭 입력해 주세요." : "";
    if (kind === "number" || kind === "slider") {
      if (!Number.isFinite(value)) return "숫자로 입력해 주세요.";
      if (Number.isFinite(field.min) && value < field.min) return `${formatValue(field.min, "number", unit)} 이상으로 입력해 주세요.`;
      if (Number.isFinite(field.max) && value > field.max) return `${formatValue(field.max, "number", unit)} 이하로 입력해 주세요.`;
      return "";
    }
    if (kind === "select") return list(field.options).some((item) => item?.id === value) ? "" : "목록에서 골라 주세요.";
    const text = String(value), length = [...text].length;
    if (Number.isInteger(field.min_length) && length < field.min_length) return `${field.min_length}자 이상 입력해 주세요.`;
    if (Number.isInteger(field.max_length) && length > field.max_length) return `${field.max_length}자 이하로 입력해 주세요.`;
    if (typeof field.pattern === "string" && field.pattern) {
      let rule = null;
      // 서버(re.fullmatch)처럼 값 전체가 맞아야 한다. 잘못된 규칙은 건너뛴다(서버가 다시 검사한다).
      try { rule = new RegExp(`^(?:${field.pattern})$`, "u"); } catch (_) { /* 건너뜀 */ }
      if (rule && !rule.test(text)) return str(field.error) || "형식을 확인해 주세요.";
    }
    return "";
  }

  // ── 차트(SVG 직접 그리기). 색은 계열 번호 클래스(ab-s0…)로만 정한다 ──
  function legend(items) {
    const box = el("ul", "ab-legend");
    for (const [index, name, value] of items) {
      const line = el("li", ""), mark = el("span", `ab-swatch ab-s${index % 6}${index >= 6 ? " ab-s-alt" : ""}`);
      mark.setAttribute("aria-hidden", "true");
      line.append(mark, el("span", "", name));
      if (value) line.append(el("span", "ab-fine ab-legend-value", value));
      box.append(line);
    }
    return box;
  }
  const seriesClass = (index) => `ab-s${index % 6}${index >= 6 ? " ab-s-alt" : ""}`;
  // 막대: 항목마다 이름·값 한 줄과 가로 막대(계열 수만큼). 폭은 %라 글자 크기가 화면 폭에 끌려가지 않는다.
  function drawBars(figure, labels, series, show) {
    const peak = Math.max(...series.flatMap((item) => item.values.map(Math.abs)), 0) || 1;
    labels.forEach((label, at) => {
      const row = el("div", "ab-bar-row"), headLine = el("div", "ab-bar-head");
      headLine.append(el("span", "", label), el("span", "ab-bar-value", series.map((item) => show(item.values[at])).join(" · ")));
      const chart = svg("svg", { class: "ab-bars", width: "100%", height: series.length * 12 + 2, "aria-hidden": "true", focusable: "false" });
      series.forEach((item, index) => {
        chart.append(svg("rect", { class: `ab-bar ${seriesClass(index)}`, x: 0, y: index * 12 + 1, rx: 4, height: 10,
          width: `${Math.max(Math.abs(item.values[at]) / peak * 100, item.values[at] ? 1 : 0).toFixed(2)}%` }));
      });
      row.append(headLine, chart); figure.append(row);
    });
  }
  function drawLine(figure, labels, series, show, filled) {
    const all = series.flatMap((item) => item.values), top = Math.max(...all, 0), bottom = Math.min(...all, 0), span = top - bottom || 1;
    const x = (index) => (labels.length === 1 ? 50 : index / (labels.length - 1) * 100), y = (value) => 2 + (top - value) / span * 36;
    const chart = svg("svg", { class: "ab-plot", viewBox: "0 0 100 40", preserveAspectRatio: "none", "aria-hidden": "true", focusable: "false" });
    for (const level of [0, 0.5, 1]) chart.append(svg("line", { class: "ab-grid", x1: 0, x2: 100, y1: 2 + level * 36, y2: 2 + level * 36 }));
    series.forEach((item, index) => {
      const points = item.values.map((value, at) => `${x(at).toFixed(2)},${y(value).toFixed(2)}`);
      if (labels.length === 1) points.unshift(`0,${y(item.values[0]).toFixed(2)}`), points.push(`100,${y(item.values[0]).toFixed(2)}`);
      if (filled) chart.append(svg("polygon", { class: `ab-area ${seriesClass(index)}`, points: [`${points[0].split(",")[0]},${y(bottom).toFixed(2)}`, ...points, `${points[points.length - 1].split(",")[0]},${y(bottom).toFixed(2)}`].join(" ") }));
      chart.append(svg("polyline", { class: `ab-line ${seriesClass(index)}`, points: points.join(" ") }));
    });
    const scale = el("div", "ab-scale");
    scale.append(el("span", "", show(top)), el("span", "", show(bottom)));
    const axis = el("div", "ab-axis");
    // 이름표가 많으면 처음·가운데·끝만 적는다(값 전체는 aria-label과 대체 글에 있다).
    const picks = labels.length <= 7 ? labels.map((_, index) => index) : [0, Math.floor((labels.length - 1) / 2), labels.length - 1];
    for (const index of picks) axis.append(el("span", "", labels[index]));
    const body = el("div", "ab-plot-box"); body.append(scale, chart, axis);
    figure.append(body);
  }
  function drawPie(figure, labels, values, show) {
    const parts = values.map((value) => Math.max(0, value)), total = parts.reduce((sum, value) => sum + value, 0);
    if (!total) return figure.append(el("p", "ab-fine", "표시할 값이 없어요."));
    const chart = svg("svg", { class: "ab-pie", viewBox: "0 0 100 100", "aria-hidden": "true", focusable: "false" });
    let turn = 0;
    const point = (ratio) => `${(50 + 46 * Math.sin(ratio * 2 * Math.PI)).toFixed(3)} ${(50 - 46 * Math.cos(ratio * 2 * Math.PI)).toFixed(3)}`;
    parts.forEach((value, index) => {
      if (!value) return;
      const share = value / total, from = turn; turn += share;
      chart.append(share > 0.9999 ? svg("circle", { class: `ab-slice ${seriesClass(index)}`, cx: 50, cy: 50, r: 46 })
        : svg("path", { class: `ab-slice ${seriesClass(index)}`, d: `M50 50 L${point(from)} A46 46 0 ${share > 0.5 ? 1 : 0} 1 ${point(turn)} Z` }));
    });
    figure.append(chart, legend(labels.map((label, index) => [index, label, `${show(values[index])} · ${percentFormat.format(parts[index] / total * 100)}%`])));
  }

  // ── 블록 하나 ──
  function fill(view, block) {
    const known = block && typeof block === "object" && Number(block.v) <= VERSION && typeof DRAW[block.type] === "function";
    const draft = block?.id === view.block?.id ? view.choiceDraft?.() : null;
    view.choiceDraft = null;
    view.block = block; view.controls = []; view.locked = false;
    let parts = null;
    if (known) {
      try { parts = DRAW[block.type](view, block, draft); } catch (_) { parts = null; view.controls = []; }  // 모양이 어긋난 블록은 대체 글로
    }
    view.node.className = parts ? `agent-block ab-type-${block.type}${block.x_plain === true ? " ab-plain" : ""}` : "agent-block ab-fallback";
    view.node.dataset.block = str(block?.id);
    delete view.node.dataset.busy;
    view.node.replaceChildren(...(parts || [el("p", "ab-text", str(block?.fallback))]));
    setLocked(view, false);
  }
  function blockNode(block, ctx) {
    // 대체 글도 없는 모르는 블록은 그릴 것이 없다.
    if (!block || typeof block !== "object") return null;
    const known = Number(block.v) <= VERSION && typeof DRAW[block.type] === "function";
    if (!known && !str(block.fallback)) return null;
    const view = { ctx, node: el("section", "agent-block"), block, controls: [], locked: false };
    view.node.agentBlockView = view;
    if (typeof block.id === "string") ctx.views.set(block.id, view);
    fill(view, block);
    return view.node;
  }
  function viewOf(node, blockId) {
    const ctx = node?.agentBlocksContext || node?.agentBlockView?.ctx;
    return ctx?.views.get(blockId) || (node?.agentBlockView?.block?.id === blockId ? node.agentBlockView : null);
  }

  // 같은 자리·같은 id·같은 종류로 놓인 두 블록 목록에서 내용이 바뀐 블록만 고른다. 자리가 달라졌으면 null(전체를 다시 그린다).
  // 탭 블록은 탭 틀(이름·순서)이 그대로면 안에서 바뀐 블록만 고른다: 탭 블록을 통째로 다시 그리면 첫 탭으로 돌아가기 때문이다.
  function changedBlocks(before, after) {
    if (!Array.isArray(before) || !Array.isArray(after) || before.length !== after.length) return null;
    const out = [], seen = new Set();
    for (let index = 0; index < after.length; index++) {
      const old = before[index], now = after[index];
      if (typeof now?.id !== "string" || seen.has(now.id) || old?.id !== now.id || old.type !== now.type) return null;
      seen.add(now.id);
      if (JSON.stringify(old) === JSON.stringify(now)) continue;
      const inner = now.type === "tabs" ? changedTabs(old, now) : null;
      if (inner) out.push(...inner); else out.push(now);
    }
    return out;
  }
  function changedTabs(old, now) {
    const shell = (block) => JSON.stringify({ ...block, tabs: Array.isArray(block.tabs) ? block.tabs.map((tab) => ({ ...tab, blocks: null })) : block.tabs });
    if (!Array.isArray(old.tabs) || !Array.isArray(now.tabs) || shell(old) !== shell(now)) return null;
    const out = [];
    for (let index = 0; index < now.tabs.length; index++) {
      const inner = changedBlocks(old.tabs[index]?.blocks, now.tabs[index]?.blocks);
      if (!inner) return null;
      out.push(...inner);
    }
    return out;
  }
  function findBlock(blocks, id) {
    for (const block of Array.isArray(blocks) ? blocks : []) {
      if (block?.id === id) return block;
      for (const tab of Array.isArray(block?.tabs) ? block.tabs : []) { const found = findBlock(tab?.blocks, id); if (found) return found; }
    }
    return null;
  }

  globalThis.AgentBlocks = {
    version: VERSION,
    // 폴링으로 받은 새 블록 목록에서 바뀐 블록만(없으면 빈 목록, 자리가 바뀌었으면 null) · id로 블록 찾기(탭 안 포함).
    changed: changedBlocks,
    find: findBlock,
    types: Object.keys(DRAW),
    // blocks를 그린 묶음 노드를 돌려준다. disabled면 보기만 한다(조작을 내보내지 않는다).
    render(blocks, { onAction = null, disabled = false } = {}) {
      const box = el("div", "agent-blocks");
      const ctx = { onAction, disabled: disabled === true, views: new Map() };
      box.agentBlocksContext = ctx;
      for (const block of list(blocks)) { const node = blockNode(block, ctx); if (node) box.append(node); }
      return box;
    },
    // 서버가 돌려준 블록으로 그 자리(같은 id)를 다시 그린다. node는 render()가 준 묶음이나 블록 노드. 그렸으면 true.
    update(node, block) {
      const view = block && typeof block.id === "string" ? viewOf(node, block.id) : null;
      if (!view) return false;
      fill(view, block);
      return true;
    },
    // 조작을 보내지 못했을 때 그 블록의 잠금을 푼다(입력한 값은 그대로 둔다). lock은 다시 그린 뒤 잠금을 되살릴 때 쓴다.
    unlock(node, blockId) { const view = viewOf(node, blockId); if (view) setLocked(view, false); return !!view; },
    lock(node, blockId) { const view = viewOf(node, blockId); if (view) setLocked(view, true); return !!view; },
    formatValue,
  };
})();
