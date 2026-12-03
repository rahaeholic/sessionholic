// 라이언 전용 에이전트 창: 홀릭이(썸머홀릭 회사 운영 에이전트, 2026-11-30)와 뷰링이(BEAULINK PC 앱 프로세스, 2026-12-02)에게
// 라이언이 직접 업무를 맡기는 별도 진입점. 두 에이전트는 같은 계약(/v1/app/*)이라 이 코드 하나를 에이전트 설정만 바꿔 쓴다.
// 이 창에서 시작한 대화만 보이며 원이 기록과 섞지 않는다. 회사 대화 본문은 화면 메모리에만 두고, 전송 대기 중인
// 한 건만 sessionStorage(에이전트별 키)에 남긴다(전송 여부가 불명일 때 같은 request_id로 다시 확인하기 위해).
// 상태(초안·대기분·중지·다시 보내기·읽음)는 에이전트마다 따로 둔다. 다시 보내기 파생 ID 규칙은 두 에이전트가 같다.
// 1단계: 접수·이어 지시·상태·목록·읽음·중지. 2단계(2026-12-03): 답에 실린 공통 블록(blocks, web/agent-blocks.js)을
// 그리고 블록 조작을 ${base}/action으로 돌려준다. 블록이 없는 답과 agent-blocks.js가 없는 화면은 1단계와 똑같이 동작한다.
(() => {
  const $ = (id) => document.getElementById(id);
  function mountAgent(cfg) {
    const { key: agent, name, base } = cfg;
    const dialog = $(`${agent}-dialog`), open = $(`${agent}-open`);
    if (!dialog || !open) return;
    const side = $(`${agent}-side`), main = $(`${agent}-main`), menuButton = $(`${agent}-menu`), scrim = $(`${agent}-scrim`);
    const messages = $(`${agent}-messages`), status = $(`${agent}-status`), subject = $(`${agent}-subject`);
    const form = $(`${agent}-form`), input = $(`${agent}-input`), chipBox = $(`${agent}-chips`), badgeNode = $(`${agent}-badge`);
    const pendingKey = `sessionholic:${agent}:pending`;
    const maxTextBytes = 8000;  // 접수 한도(앞뒤 공백 제외, UTF-8, 두 에이전트 같은 계약)
    const uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}";
    const requestPattern = new RegExp(`^${uuid}$`), chatPattern = new RegExp(`^rchat_${uuid}$`);
    const uncertainText = "보낸 내용이 이미 전달됐을 수 있어요. 결과를 확인한 뒤 필요할 때만 다시 보내요.";
    // 빠른 시작: 입력창에 문장을 채울 뿐 보내지 않는다(별도 경로가 아니다).
    const chips = cfg.chips;
    const codeText = {
      [cfg.unavailable]: cfg.unavailableText, AUTH_REQUIRED: `${name} 연결 토큰을 확인해 주세요.`,
      RATE_LIMIT: "요청이 많아 잠시 받지 않고 있어요. 잠시 뒤 다시 보내 주세요.",
      RYAN_APP_TEXT_TOO_LARGE: "업무 내용이 너무 길어요. 나눠서 보내 주세요.", RYAN_APP_TEXT_REQUIRED: "업무 내용을 적어 주세요.",
      RYAN_APP_CHAT_NOT_FOUND: "대화를 찾지 못했어요.", RYAN_APP_REQUEST_CONFLICT: "같은 요청 ID로 다른 내용이 이미 접수됐어요.",
      RYAN_APP_REQUEST_INVALID: "요청 형식을 확인해 주세요.", RYAN_APP_MESSAGE_NOT_FOUND: "메시지를 찾지 못했어요.",
      FILE_NOT_FOUND: "파일을 찾지 못했어요. PC에서 옮겼거나 지웠을 수 있어요.", FILE_NOT_TEXT: "글로 볼 수 없는 파일이에요. PC에 저장돼 있어요.",
    };
    // 중지(${base}/stop) 결과와 중지된 차례의 문구(홀릭이 계약 2026-12-01). 구버전 issuer는 이 코드를 보내지 않는다.
    const stopConfirm = "중지할까요? 진행 중인 작업이 일부 반영됐을 수 있어요.";
    const stopResult = { not_running: "지금은 끊을 수 있는 실행이 없어요. 결과를 확인하고 있어요.", final: "이미 끝난 작업이에요." };
    const stopUncertain = "중지 요청이 전달됐는지 확인하지 못했어요.";
    const clockFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "numeric", minute: "2-digit", hour12: true });
    const dayFormat = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
    let api = null, enabled = false, timer = 0, reading = false, again = false;
    // authEpoch: 잠그기·다시 로그인으로 지난 응답을 버린다. viewEpoch: 다른 대화로 옮기면 그 전 대화의 상세 응답을 버린다.
    let authEpoch = 0, viewEpoch = 0;
    let chats = null, listError = "", detail = null, detailError = "", notice = "", currentId = null;  // currentId null = 새 업무
    let pending = null, pendingState = "uncertain", sending = false;
    let drawerOpen = false, composing = false, compositionEndedAt = 0, sideKey = "";
    const readSent = new Map();  // 대화별로 읽음을 보낸 시각(ms): 4초 폴링마다 다시 보내지 않게
    // 대화별 입력 초안("new" = 새 업무). 입력창은 지금 열린 대화의 것이라, 옮길 때 여기 맡겨 두고 돌아오면 꺼낸다.
    const drafts = new Map();
    const draftKey = (id) => id || "new";
    // 중지: 메시지 request_id별 진행 상태("sending" 보내는 중 · "uncertain" 결과 불명 · "stopping" 신호 보냄).
    // 결과 불명이면 같은 request_id로만 다시 보낸다(중지는 멱등).
    // resendIds: 보류 메시지 request_id → 다시 보내기 request_id(원본에서 정해지는 값의 계산 결과만 기억한다).
    // 다시 보냈는지는 이 기억이 아니라 서버 대화 목록·전송 대기분으로 판단한다(새로고침·다른 기기에서도 같다).
    const stops = new Map(), resendIds = new Map();
    // 공통 블록: blockNodes는 답(request_id)별로 그려 둔 블록 노드(폴링으로 다시 그려도 입력하던 값·펼친 상세가 남게 재사용한다).
    // actions는 블록("답 request_id:블록 id")별 조작 상태: "sending" 보내는 중 · "uncertain" 결과 불명(같은 request_id·같은 본문으로만
    // 다시 보낸다) · "done" 서버가 돌려준 블록으로 바꿈(대화 상세가 따라올 때까지 그 블록을 유지한다).
    const canBlocks = typeof AgentBlocks !== "undefined";
    const blockNodes = new Map(), actions = new Map();
    const actionUncertain = "눌렀는지 확인하지 못했어요.";
    let ticker = 0, elapsedNodes = [];
    // 결과 파일(cfg.files, 뷰링이 2026-12-04): 답 아래 파일 칩과 화면 안 보기 창. fileButtons는 지금 그려진 칩("답 request_id:파일 id" → 노드)이고,
    // 다시 그려 노드가 바뀌어도 이 키로 초점을 돌려준다. viewToken은 다른 파일을 열거나 창을 닫은 뒤에 온 늦은 응답을 버린다.
    const fileButtons = new Map(), csvRows = 500;
    let viewer = null, viewToken = 0;
    // PC 연결 확인(cfg.health, 뷰링이): 연결이 확인되기 전과 끊긴 동안은 보내기·다시 보내기를 모두 막고(대기열 없음),
    // 화면 잠김은 안내만 한다(대화는 된다). connection: "checking"(확인 전) · "online" · "offline".
    const banner = cfg.health ? $(`${agent}-banner`) : null, sendButton = $(`${agent}-send`);
    let connection = "checking", screen = "ready";
    const offlineText = "PC 연결 안 됨 — 지금은 보낼 수 없어요. PC가 켜지면 다시 보내 주세요.";
    const checkingText = "PC 연결을 확인하고 있어요…";
    function blockedOffline() {
      if (!cfg.health || connection === "online") return false;
      notice = connection === "offline" ? offlineText : checkingText; render(); return true;
    }
    function setConnection(value, screenValue = screen) {
      connection = value; screen = screenValue;
      if (value === "online" && (notice === offlineText || notice === checkingText)) notice = "";
      if (dialog.open) render();  // 목록 응답을 기다리지 않고 배너·버튼에 바로 반영한다
    }
    // 목록·상세·전송이 PC 연결 실패(503)로 끝나도 바로 끊김으로 본다(다음 health 성공 전까지 보내기를 막는다).
    // 연결 실패를 본 횟수. 실패보다 먼저 보낸 health의 늦은 성공 응답이 그 실패를 덮지 않게 한다.
    let failures = 0;
    function noteUnavailable(error) {
      if (cfg.health && Number(error?.status) === 503) { failures += 1; setConnection("offline"); }
    }
    async function checkHealth(current) {
      const seen = failures;
      try {
        const data = await api(`${base}/health`);
        if (current !== authEpoch) return;
        if (data?.ok === true && seen !== failures) return;  // 이 확인을 보낸 뒤 실패가 있었다. 다음 확인이 정한다.
        setConnection(data?.ok === true ? "online" : "offline", typeof data?.screen === "string" ? data.screen : "unavailable");
      } catch (error) {
        if (current === authEpoch && !error?.unauthorized) setConnection("offline");
      }
    }

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text != null) node.textContent = text;
      return node;
    }
    function action(label, fn, className = "") {
      const node = el("button", className, label); node.type = "button";
      node.addEventListener("click", fn);
      return node;
    }
    function touchDevice() { return !!globalThis.matchMedia?.("(pointer: coarse)")?.matches; }
    function at(value) { const ms = typeof value === "string" ? Date.parse(value) : NaN; return Number.isFinite(ms) ? ms : 0; }
    function timeLabel(value) {
      const ms = at(value);
      if (!ms) return "";
      const date = new Date(ms);
      if (dayFormat.format(date) === dayFormat.format(new Date())) return clockFormat.format(date);
      const [, month, day] = dayFormat.format(date).split("-");
      return `${Number(month)}/${Number(day)}`;
    }
    function describe(error) {
      const message = String(error?.message || "");
      return codeText[message] || (/^[A-Z][A-Z0-9_]{1,100}$/.test(message) ? `처리하지 못했어요(${message}).` : message || "처리하지 못했어요.");
    }
    // 보드나 홀릭이가 받지 않았다고 확정한 거절(4xx). 연결 실패·503·시간 초과는 전달됐을 수 있다.
    // 429(요청 많음)는 거절이 아니다: 응답이 유실된 앞선 전송이 이미 접수됐을 수 있어 같은 request_id로 다시 확인한다.
    // 403 csrf_expired도 이번 시도만 거절한 것이다(보드가 처리 전에 막았다). 앞 시도의 접수 여부는 아직 모르므로 같은 ID로 다시 확인한다.
    function refused(error) {
      const code = Number(error?.status);
      return !error?.unauthorized && code >= 400 && code < 500 && code !== 408 && code !== 429 && error?.code !== "csrf_expired";
    }

    function savedPending() {
      try {
        const value = JSON.parse(sessionStorage.getItem(pendingKey) || "null");
        if (value && typeof value.text === "string" && requestPattern.test(value.request_id) &&
            (value.chat_id === undefined || chatPattern.test(value.chat_id))) return value;
      } catch (_) { /* 저장소를 못 쓰면 대기분 없이 시작한다 */ }
      return null;
    }
    function savePending(value) {
      pending = value;
      try { if (value) sessionStorage.setItem(pendingKey, JSON.stringify(value)); else sessionStorage.removeItem(pendingKey); } catch (_) {}
    }
    // 대기분이 서버에 나타났으면 지운다: 새 업무는 목록의 rchat_<request_id>, 이어 지시는 그 대화의 requestId.
    function settleFromList() {
      if (!pending || pending.chat_id || !chats) return;
      const id = `rchat_${pending.request_id}`;
      if (!chats.some((chat) => chat.id === id)) return;
      savePending(null);
      // 그사이 새 업무 입력창에 다른 글을 쓰고 있으면 옮기지 않는다(그 글이 이 대화로 가지 않게).
      if (currentId === null && !input.value.trim()) select(id, false);
    }
    function settleFromDetail(data) {
      if (!pending || !Array.isArray(data?.messages) || !data.messages.some((message) => message.requestId === pending.request_id)) return;
      const fresh = !pending.chat_id;
      savePending(null);
      // 목록 확인과 같다: 새 업무 화면에 다른 글이 없으면 접수된 대화를 연다.
      if (fresh && currentId === null && !input.value.trim() && chatPattern.test(data.id)) {
        select(data.id, false);
        if (currentId === data.id) { detail = data; detailError = ""; if (dialog.open) render(); }  // 받은 상세를 바로 보여 준다
      }
    }

    function sectionOf(chat) {
      if (["unknown", "blocked", "unread"].includes(chat.attention)) return "attention";
      return ["running", "queued"].includes(chat.state) ? "running" : "recent";
    }
    function attentionCount() { return (chats || []).filter((chat) => sectionOf(chat) === "attention").length; }
    function badge() {
      const count = enabled ? attentionCount() : 0;
      badgeNode.hidden = !count; badgeNode.textContent = count > 99 ? "99+" : String(count);
      open.setAttribute("aria-label", count ? `${name} 열기, 확인 필요 ${count}` : `${name} 열기`);
    }
    function chatMeta(chat) {
      const state = chat.attention === "unknown" ? "결과 확인 필요" : chat.attention === "blocked" ? "멈춤 · 확인 필요"
        : chat.attention === "unread" ? "새 답" : chat.state === "running" ? (chat.progress || "작업 중")
        : chat.state === "queued" ? "순서 대기" : "완료";
      const time = timeLabel(chat.updatedAt);
      return time ? `${state} · ${time}` : state;
    }
    // 목록 점의 색: 확인 필요(결과 불명·멈춤) · 새 답 · 진행 중 · 완료. 글자(chatMeta)가 같은 뜻을 말한다(색만으로 구분하지 않는다).
    function toneOf(chat) {
      return ["unknown", "blocked"].includes(chat.attention) ? "alert" : chat.attention === "unread" ? "unread"
        : ["running", "queued"].includes(chat.state) ? "running" : "done";
    }
    function sideItem(key, label, meta, fn, tone = "") {
      const node = action("", fn, "woni-side-item holicii-item"); node.dataset.side = key;
      if (tone) node.dataset.tone = tone;
      node.append(el("span", "woni-side-label", label));
      if (meta) node.append(el("span", "holicii-item-meta", meta));
      return node;
    }
    function renderSide() {
      const rows = chats || [];
      const key = JSON.stringify([currentId, listError, chats === null, rows.map((chat) => [chat.id, chat.title, chatMeta(chat), sectionOf(chat), toneOf(chat)])]);
      if (key === sideKey) return;
      sideKey = key;
      const fresh = action("새 업무", () => select(null), "holicii-new");
      fresh.dataset.side = "new";
      if (currentId === null) fresh.setAttribute("aria-current", "page");
      const nodes = [fresh];
      for (const [name, label] of [["attention", "확인이 필요한 일"], ["running", "진행 중"], ["recent", "최근 대화"]]) {
        const shown = rows.filter((chat) => sectionOf(chat) === name);
        if (!shown.length) continue;
        nodes.push(el("p", "woni-side-heading", name === "recent" ? label : `${label} · ${shown.length}`));
        for (const chat of shown) {
          const item = sideItem(chat.id, chat.title || "제목 없는 업무", chatMeta(chat), () => select(chat.id), toneOf(chat));
          if (chat.id === currentId) item.setAttribute("aria-current", "page");
          nodes.push(item);
        }
      }
      if (chats === null) nodes.push(el("p", "woni-side-note", listError || "목록을 불러오고 있어요."));
      else if (!rows.length) nodes.push(el("p", "woni-side-note", "아직 대화가 없어요."));
      else if (listError) nodes.push(el("p", "woni-side-note", listError));
      const active = document.activeElement, focusKey = side.contains?.(active) ? active.dataset?.side : null;
      side.replaceChildren(...nodes);
      if (focusKey) nodes.find((node) => node.dataset?.side === focusKey)?.focus?.({ preventScroll: true });
    }

    // before·after: 말풍선 글 위와 아래(시각 뒤)에 붙일 노드(공통 블록). 블록만 있고 글이 빈 답은 빈 말풍선을 숨긴다.
    function bubble(role, body, { time = null, state = null, markdown = false, before = null, after = null } = {}) {
      const article = el("article", `woni-message ${role}`), content = el("div", "woni-message-body");
      article.append(el("span", "sr-only", role === "user" ? "라이언" : name));
      if (before) article.append(before);
      if ((before || after) && body === "") content.hidden = true;
      if (Array.isArray(body)) content.append(...body);
      else if (markdown && typeof MessageFormat !== "undefined") MessageFormat.render(content, body);
      else content.textContent = body;
      if (state) article.dataset.state = state;
      const clock = timeLabel(time);
      if (clock && role === "user") {
        const line = el("div", "woni-message-line"), stamp = el("time", "woni-sent-time", clock);
        stamp.dateTime = time; stamp.setAttribute("aria-label", `보낸 시각 ${clock}`);
        line.append(stamp, content); article.append(line);
      } else {
        article.append(content);
        if (clock) {
          const stamp = el("time", "woni-answer-time", clock);
          stamp.dateTime = time; stamp.setAttribute("aria-label", `답한 시각 ${clock}`);
          article.append(stamp);
        }
      }
      if (after) article.append(after);
      return article;
    }
    // 공통 블록이 실린 답: 글은 body(없으면 reply)로, 승인 블록은 글 위에, 나머지는 글 아래에 그린다.
    function blockRow(message) {
      const cacheKey = `${currentId}:${message.requestId}`, json = JSON.stringify(message.blocks);
      let entry = blockNodes.get(cacheKey);
      if (!entry || entry.json !== json) {
        // 블록의 자리와 종류가 그대로면 바뀐 블록만 다시 그린다(다른 블록의 열어 둔 탭·작성 중인 폼·고른 값이 남는다).
        const changed = entry ? changedBlocks(entry.blocks, message.blocks) : null;
        if (changed && changed.every((block) => [entry.top, entry.rest].some((box) => box && AgentBlocks.update(box, block)))) {
          entry.json = json; entry.blocks = message.blocks;
        } else {
          const onAction = (event) => blockAction(message.requestId, event);
          const top = message.blocks.filter((block) => block?.type === "approval"), rest = message.blocks.filter((block) => block?.type !== "approval");
          entry = { json, blocks: message.blocks, top: top.length ? AgentBlocks.render(top, { onAction }) : null,
            rest: rest.length ? AgentBlocks.render(rest, { onAction }) : null };
          if (entry.top) entry.top.className += " is-top";
          blockNodes.set(cacheKey, entry);
        }
        // 다시 그린 블록에 진행 중인 조작 상태를 되살린다: 서버가 돌려준 블록이 있으면 그것으로, 보내는 중·불명이면 잠근다.
        for (const [key, act] of actions) {
          if (!key.startsWith(`${message.requestId}:`)) continue;
          const id = act.body.block_id, now = JSON.stringify(findBlock(message.blocks, id));
          if (act.phase === "done" && now !== act.pressed) { actions.delete(key); continue; }  // 대화 상세가 따라왔다
          for (const box of [entry.top, entry.rest]) {
            if (!box) continue;
            if (act.phase === "done") AgentBlocks.update(box, act.block); else AgentBlocks.lock(box, id);
          }
        }
      }
      const row = bubble("assistant", typeof message.body === "string" ? message.body : message.reply,
        { time: message.replyAt, markdown: true, before: entry.top, after: entry.rest });
      for (const [key, act] of actions) {
        if (!key.startsWith(`${message.requestId}:`) || act.phase === "done") continue;
        const line = el("div", "woni-send-status agent-action-line", act.phase === "sending" ? "보내는 중…" : actionUncertain);
        line.setAttribute("role", "status");
        if (act.phase === "uncertain") line.append(action("다시 시도", () => blockAction(message.requestId, null, key)));
        row.append(line);
      }
      return row;
    }
    function sizeLabel(bytes) {
      if (bytes < 1024) return `${bytes}B`;
      const kb = bytes / 1024;
      return kb < 1024 ? `${kb < 10 ? kb.toFixed(1) : Math.round(kb)}KB` : `${(kb / 1024).toFixed(1)}MB`;
    }
    // 답 아래 파일 칩 줄. 글로 볼 수 있는 파일은 누르면 보기 창을 열고, 그 밖(other)은 누를 수 없고 PC에 있다고만 알린다.
    function fileRow(message) {
      const files = (Array.isArray(message.files) ? message.files : [])
        .filter((file) => file && typeof file.id === "string" && typeof file.name === "string");
      if (!files.length) return null;
      const row = el("div", "woni-message-files agent-files");
      row.setAttribute("role", "group"); row.setAttribute("aria-label", "결과 파일");
      for (const file of files) {
        const viewable = file.kind !== "other", key = `${message.requestId}:${file.id}`;
        const chip = viewable ? action("", () => openFile(message.requestId, file), "woni-message-file agent-file")
          : el("span", "woni-message-file agent-file is-static");
        const size = Number.isFinite(file.size) ? sizeLabel(file.size) : "";
        chip.append(el("span", "agent-file-name", file.name || "이름 없는 파일"),
          el("span", "agent-file-meta", viewable ? size : [size, "PC에 저장됨"].filter(Boolean).join(" · ")));
        if (viewable) { chip.dataset.file = key; chip.setAttribute("aria-haspopup", "dialog"); fileButtons.set(key, chip); }
        row.append(chip);
      }
      return row;
    }
    // 보기 창은 처음 열 때 만든다(에이전트 창 안의 모달). Esc와 닫기 버튼으로 닫고, 닫으면 본문을 비우고 누른 칩으로 초점을 돌려준다.
    function fileViewer() {
      if (viewer) return viewer;
      const box = el("dialog", "plan-dialog agent-file-dialog"), top = el("div", "dialog-top"), title = el("h2", "", "");
      const close = action("×", () => box.close(), "icon-button"), body = el("div", "dialog-body agent-file-body");
      close.setAttribute("aria-label", "파일 보기 닫기");
      title.id = `${agent}-file-title`; box.setAttribute("aria-labelledby", title.id);
      top.append(el("p", "eyebrow", "결과 파일"), close); box.append(top, title, body);
      viewer = { box, title, body, key: null };
      box.addEventListener("close", () => {
        const key = viewer.key;
        viewToken++; viewer.key = null; viewer.loading = false; body.replaceChildren();
        if (dialog.open) fileButtons.get(key)?.focus?.({ preventScroll: true });
      });
      dialog.append(box);
      return viewer;
    }
    function closeViewer() { if (viewer?.box.open) viewer.box.close(); }
    // 쉼표·따옴표("" = 따옴표 한 글자, 따옴표 안의 쉼표·줄바꿈은 칸의 내용)를 처리한다. 머리 줄 뒤로 limit행까지만 읽고 멈춘다.
    function parseCsv(text, limit) {
      const rows = []; let row = [], cell = "", quoted = false, index = text.charCodeAt(0) === 0xfeff ? 1 : 0;
      const endRow = () => { row.push(cell); cell = ""; if (row.length > 1 || row[0] !== "") rows.push(row); row = []; };
      for (; index < text.length; index++) {
        const ch = text[index];
        if (quoted) {
          if (ch !== '"') cell += ch;
          else if (text[index + 1] === '"') { cell += '"'; index++; }
          else quoted = false;
        } else if (ch === '"' && cell === "") quoted = true;
        else if (ch === ",") { row.push(cell); cell = ""; }
        else if (ch === "\n" || ch === "\r") {
          if (ch === "\r" && text[index + 1] === "\n") index++;
          endRow();
          if (rows.length > limit) return { rows, more: /\S/.test(text.slice(index + 1)) };
        } else cell += ch;
      }
      if (cell !== "" || row.length) endRow();
      return { rows, more: false };
    }
    function fileBody(data) {
      const nodes = [], note = (text) => nodes.push(el("p", "agent-file-note", text));
      if (data.truncated === true) note("파일이 길어 앞부분만 보여요. 전체는 PC에 저장돼 있어요.");
      if (!data.text) { note("내용이 비어 있어요."); return nodes; }
      if (data.kind === "csv") {
        const { rows, more } = parseCsv(data.text, csvRows);
        if (!rows.length) { note("내용이 비어 있어요."); return nodes; }
        if (more) note(`앞 ${csvRows}행만 보여요.`);
        const width = Math.max(...rows.map((row) => row.length));
        const wrap = el("div", "message-table-wrap"), table = el("table", "message-table"), head = el("thead"), body = el("tbody");
        rows.forEach((cells, index) => {
          const line = el("tr");
          for (let column = 0; column < width; column++) line.append(el(index ? "td" : "th", "", cells[column] ?? ""));
          (index ? body : head).append(line);
        });
        wrap.tabIndex = 0;  // 가로로 넘치는 표를 키보드로도 밀 수 있게
        table.append(head, body); wrap.append(table); nodes.push(wrap);
      } else if (data.kind === "markdown" && typeof MessageFormat !== "undefined") {
        const content = el("div", "agent-file-markdown");
        MessageFormat.render(content, data.text); nodes.push(content);
      } else {
        // json은 줄을 꺾지 않고 가로로 밀고, 그 밖의 글은 창 폭에서 꺾는다.
        const pre = el("pre", data.kind === "json" ? "message-code" : "message-code agent-file-text", data.text);
        pre.tabIndex = 0; nodes.push(pre);
      }
      return nodes;
    }
    async function openFile(requestId, file) {
      const chat = currentId;
      if (!api || !chat) return;
      const view = fileViewer(), key = `${requestId}:${file.id}`;
      if (view.box.open && view.key === key && view.loading) return;  // 같은 파일을 받는 중에 또 누른 것(연타)은 다시 부르지 않는다
      const token = ++viewToken, current = authEpoch;
      view.key = key; view.loading = true; view.title.textContent = file.name || "이름 없는 파일";
      const loading = el("p", "agent-file-note", "불러오고 있어요…"); loading.setAttribute("role", "status");
      view.body.replaceChildren(loading);
      if (!view.box.open) view.box.showModal();
      const stale = () => current !== authEpoch || token !== viewToken || currentId !== chat;
      try {
        const data = await api(`${base}/file?id=${encodeURIComponent(chat)}&request=${encodeURIComponent(requestId)}&file=${encodeURIComponent(file.id)}`);
        if (stale()) return;
        if (typeof data?.text !== "string") throw new Error("파일 내용을 받지 못했어요.");
        view.loading = false;
        view.body.replaceChildren(...fileBody({ ...data, kind: typeof data.kind === "string" ? data.kind : file.kind }));
      } catch (error) {
        if (stale()) return;
        view.loading = false;
        const line = el("p", "agent-file-note is-failed", `파일을 열지 못했어요. ${describe(error)}`); line.setAttribute("role", "alert");
        const nodes = [line];
        // 확정 거절(없는 파일·글이 아닌 파일)은 다시 시도해도 같다. 그 밖(연결 실패 등)에만 다시 시도를 둔다.
        if (!refused(error)) nodes.push(action("다시 시도", () => openFile(requestId, file), "agent-file-retry"));
        view.body.replaceChildren(...nodes);
      }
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
      for (const block of blocks || []) {
        if (block?.id === id) return block;
        for (const tab of Array.isArray(block?.tabs) ? block.tabs : []) { const found = findBlock(tab?.blocks, id); if (found) return found; }
      }
      return null;
    }
    function blockBoxes(requestId) {
      const entry = blockNodes.get(`${currentId}:${requestId}`);
      return entry ? [entry.top, entry.rest].filter(Boolean) : [];
    }
    // 블록 조작을 보낸다. 요청 ID는 누를 때 한 번만 만들고, 결과가 불명이면 같은 ID·같은 본문으로만 다시 보낸다(retryKey).
    // 보내기 전에 그 답까지 읽음으로 표시돼 있어야 한다(읽지 않은 답의 버튼은 서버가 받지 않는다): 아니면 읽음을 먼저 보내고 기다린다.
    async function blockAction(requestId, event, retryKey = null) {
      const chat = currentId, key = retryKey || `${requestId}:${event.blockId}`;
      const message = detail?.id === chat ? detail.messages.find((item) => item.requestId === requestId) : null;
      const blockId = key.slice(requestId.length + 1);
      // 보내지 못했거나 거절됐을 때: 잠금을 풀되 입력하던 값은 남긴다. 할 일 체크는 서버 상태와 어긋나지 않게 원래대로 다시 그린다.
      const release = () => {
        const original = findBlock(message?.blocks, blockId);
        for (const box of blockBoxes(requestId)) { if (original?.type === "tasks") AgentBlocks.update(box, original); else AgentBlocks.unlock(box, blockId); }
      };
      if (retryKey && actions.get(key)?.phase !== "uncertain") return;
      if (!api || !chat || !message || actions.get(key)?.phase === "sending") { if (!actions.has(key)) release(); return; }
      if (blockedOffline()) { if (!actions.has(key)) release(); return; }
      // 진행 블록의 중지는 블록 조작으로 보내지 않는다(규격 v1: 각 화면의 기존 중지 경로). 이 창의 중지 버튼과 같은 길로 잇는다.
      if (event && event.action === "stop" && findBlock(message.blocks, event.blockId)?.type === "progress") {
        release();
        const target = stopTarget();
        if (target) stopMessage(target.requestId, true); else { notice = stopResult.not_running; render(); }
        return;
      }
      // 새로 누른 조작은 새 요청 ID·본문으로 보낸다. 결과 불명(uncertain)인 기록만 같은 ID·본문으로 다시 보낸다.
      // 끝난(done) 기록을 다시 쓰면 같은 블록의 다음 누름(할 일 A 뒤 B)이 앞 조작으로 나간다.
      const prior = actions.get(key);
      const act = prior?.phase === "uncertain" ? prior : { pressed: JSON.stringify(findBlock(message.blocks, event.blockId)),
        body: { request_id: crypto.randomUUID(), chat_id: chat, block_id: event.blockId, action: event.action,
          ...(event.values && Object.keys(event.values).length ? { values: event.values } : {}) } };
      const current = authEpoch, tell = (text) => { if (currentId === chat) notice = text; };
      act.phase = "sending"; actions.set(key, act); notice = ""; render();
      try {
        if (at(message.replyAt) > Math.max(at(detail?.id === chat ? detail.readThrough : ""), 0)) {
          let read = null;
          try { read = await api(`${base}/read`, { method: "POST", body: { chat_id: chat, through: message.replyAt } }); }
          catch (error) {
            // 읽음을 보내지 못했으면 조작은 아직 나가지 않았다: 버튼을 되살리고 알린다.
            if (current !== authEpoch) return;
            actions.delete(key); release(); tell(`처리하지 못했어요. ${describe(error)}`);
            return;
          }
          if (current !== authEpoch) return;
          if (typeof read?.readThrough === "string") {
            readSent.set(chat, Math.max(readSent.get(chat) || 0, at(read.readThrough)));
            for (const item of chats || []) if (item.id === chat) {
              item.readThrough = read.readThrough;
              if (item.attention === "unread" && at(item.lastReplyAt) <= at(read.readThrough)) item.attention = null;
            }
            if (detail?.id === chat) detail.readThrough = read.readThrough;
          }
        }
        const result = await api(`${base}/action`, { method: "POST", body: act.body });
        if (current !== authEpoch) return;
        if (typeof result?.ok !== "boolean") { act.phase = "uncertain"; return; }  // 본문 유실 등: 확정이 아니다
        if (result.block && typeof result.block === "object") {
          act.phase = "done"; act.block = result.block;
          for (const box of blockBoxes(requestId)) AgentBlocks.update(box, result.block);
        } else { actions.delete(key); release(); }
        if (!result.ok) tell("처리되지 않았어요. 카드의 상태를 확인해 주세요.");
      } catch (error) {
        if (current !== authEpoch) return;
        // 확정 거절(404·409 등)은 알리고 버튼을 되살린다(대화를 다시 읽어 카드의 지금 상태로 맞춘다). 그 밖은 결과 불명.
        if (refused(error)) { actions.delete(key); release(); tell(`처리하지 못했어요. ${describe(error)}`); }
        else { act.phase = "uncertain"; noteUnavailable(error); }
      } finally {
        if (current === authEpoch) { badge(); if (dialog.open) render(); refresh(); }
      }
    }
    // 경과 시간: 서버 시각과 어긋나 음수가 되면 0으로 자른다.
    function elapsed(started) {
      const total = Math.max(0, Math.floor((Date.now() - started) / 1000));
      const hours = Math.floor(total / 3600), minutes = Math.floor(total % 3600 / 60), seconds = total % 60;
      return hours ? `${hours}시간 ${minutes}분` : minutes ? `${minutes}분 ${seconds}초` : `${seconds}초`;
    }
    // 1초마다 경과 시간 글자만 바꾼다(말풍선을 다시 만들지 않는다). 서버 조회 간격은 schedule()이 그대로 정한다.
    function tick() {
      clearTimeout(ticker); ticker = 0;
      if (!dialog.open || document.hidden || !elapsedNodes.length) return;
      ticker = setTimeout(() => {
        for (const node of elapsedNodes) { const text = elapsed(node.started); if (node.textContent !== text) node.textContent = text; }
        tick();
      }, 1000);
    }
    // 중지 대상은 열린 대화의 첫 번째 비종착 메시지(보통 실행 중인 글, 계약 12-01 정정). 이 글을 중지하면 서버가 뒤 대기 글을
    // RYAN_APP_STOPPED_PRIOR로 함께 보류한다.
    function stopTarget() {
      if (!currentId || detail?.id !== currentId) return null;
      return detail.messages.find((message) => ["running", "queued"].includes(message.state) && typeof message.reply !== "string") || null;
    }
    // 중지 버튼 줄: 대상 메시지의 상태 말풍선(실행 중 표시) 아래에 하나만 둔다.
    function stopLine(message) {
      const phase = stops.get(message.requestId);
      const line = el("div", "woni-send-status holicii-stop-line", phase === "sending" ? "중지 요청 중…" : phase === "stopping" ? "중지하는 중…"
        : phase === "uncertain" ? stopUncertain : "");
      line.setAttribute("role", "status");
      if (!phase) line.append(action("중지", () => stopMessage(message.requestId, true), "holicii-stop"));
      else if (phase === "uncertain") line.append(action("다시 중지", () => stopMessage(message.requestId, false), "holicii-stop"));
      return line;
    }
    async function stopMessage(requestId, ask) {
      if (!api || stops.get(requestId) === "sending" || stops.get(requestId) === "stopping") return;
      if (ask && !globalThis.confirm?.(stopConfirm)) return;
      // 응답은 요청한 메시지(stops)와 그때 열린 대화의 안내 줄에만 반영한다. 그사이 다른 대화로 옮겼으면 안내를 쓰지 않는다.
      const current = authEpoch, chat = currentId;
      const tell = (text) => { if (currentId === chat) notice = text; };
      stops.set(requestId, "sending"); notice = ""; render();
      try {
        const result = await api(`${base}/stop`, { method: "POST", body: { request_id: requestId } });
        if (current !== authEpoch) return;
        // 이 요청의 네 가지 state가 아니면(본문 유실로 빈 객체 등) 확정이 아니다: 결과 불명으로 같은 request_id만 다시 보낸다.
        const state = result?.requestId === requestId ? result.state : null;
        // stopped·stopping은 상세에서 그 글이 끝난 것을 볼 때까지 "중지하는 중"을 유지한다(refresh가 푼다).
        if (state === "stopping" || state === "stopped") stops.set(requestId, "stopping");
        else if (state === "not_running" || state === "final") { stops.delete(requestId); tell(stopResult[state]); }
        else stops.set(requestId, "uncertain");
      } catch (error) {
        if (current !== authEpoch) return;
        // 429·연결 실패·503은 결과 불명: 같은 request_id로만 다시 보낸다. 확정 거절(404 등)은 알리고 버튼을 되살린다.
        if (refused(error)) { stops.delete(requestId); tell(`중지하지 못했어요. ${describe(error)}`); } else stops.set(requestId, "uncertain");
      } finally {
        if (current === authEpoch) { if (dialog.open) render(); refresh(); }
      }
    }
    // 다시 보내기 request_id: SHA-256("holicii-resend:" + 원본 request_id)를 UUID v4 모양으로 자른다(라이언원 앱과 같은 식).
    // 원본에서 정해지므로 새로고침·반복 클릭·다른 기기에서 보내도 같은 ID가 나가고 홀릭이가 중복으로 거른다.
    async function resendIdOf(original) {
      const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`holicii-resend:${original}`)));
      const h = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
      return `${h.slice(0, 8)}-${h.slice(8, 12)}-4${h.slice(13, 16)}-${(parseInt(h[16], 16) & 3 | 8).toString(16)}${h.slice(17, 20)}-${h.slice(20, 32)}`;
    }
    // 계산이 끝난 파생 ID를 돌려준다. 아직이면 계산을 걸고 null(버튼은 계산이 끝난 뒤 그린다). 실패하면 다음 그리기 때 다시 계산한다.
    function resendIdFor(original) {
      if (resendIds.has(original)) return resendIds.get(original);
      resendIds.set(original, null);
      const current = authEpoch;
      Promise.resolve().then(() => resendIdOf(original)).then((id) => {
        if (current !== authEpoch) return;
        resendIds.set(original, id); if (dialog.open) render();
      }, () => { if (current === authEpoch) resendIds.delete(original); });
      return null;
    }
    // 앞 작업을 중지해서 보류된 글을 파생 request_id로 다시 보낸다(같은 글, 같은 대화). 보내는 길은 일반 전송과 같다.
    // 결과가 불명이면 전송 대기분이 같은 ID로만 다시 보낸다.
    function resendBlocked(message, id) {
      if (pending || sending) { notice = "이전 업무의 전송 여부를 먼저 확인해 주세요."; render(); return; }
      if (blockedOffline()) return;
      if (!currentId || detail?.id !== currentId) return;
      // resend: 다시 보내기 표시(화면 안에서만 쓰고 보내지 않는다). 거절돼도 초안을 건드리지 않게 한다.
      savePending({ request_id: id, text: message.text, chat_id: currentId, resend: true });
      sendPending();
    }
    // 답이 없는 메시지의 상태 한 줄. 진행률은 만들지 않고 홀릭이가 보낸 진행 문구만 그대로 쓴다.
    function stateRow(message) {
      if (typeof message.reply === "string" && canBlocks && Array.isArray(message.blocks) && message.blocks.length) return blockRow(message);
      if (typeof message.reply === "string") return bubble("assistant", message.reply, { time: message.replyAt, markdown: true });
      if (message.state === "running" && at(message.startedAt)) {
        const clock = el("span", "holicii-elapsed", elapsed(at(message.startedAt)));
        clock.started = at(message.startedAt); elapsedNodes.push(clock);
        const head = el("span", "holicii-work-head");
        const label = el("span", "", "작업 중 · "); label.append(clock);
        head.append(el("span", "holicii-pulse"), label);
        const parts = [head];
        // 진행 문구는 둘째 줄에 보이지만, 읽을 때는 한 줄로 이어지게 구분자를 화면 밖에 둔다.
        if (message.progress) parts.push(el("span", "sr-only", " · "), el("span", "holicii-work-progress", message.progress));
        return bubble("assistant", parts, { state: "working" });
      }
      if (message.state === "running") {
        const head = el("span", "holicii-work-head");
        head.append(el("span", "holicii-pulse"), el("span", "", message.progress || "작업하고 있어요"));
        return bubble("assistant", [head], { state: "working" });
      }
      // 대기 사유(예: 공용 한도 대기)를 서버가 보내면 그 문구를 쓴다.
      if (message.state === "queued") return bubble("assistant", message.progress || "순서를 기다리고 있어요", { state: "waiting" });
      if (message.state === "unknown" && message.error === "RYAN_APP_STOPPED")
        return bubble("assistant", "중지됨 — 일부 반영됐을 수 있어요. 결과를 확인해 주세요.", { state: "failed" });
      if (message.state === "blocked" && message.error === "RYAN_APP_STOPPED") return bubble("assistant", "시작 전에 중지했어요.", { state: "waiting" });
      if (message.state === "blocked" && message.error === "RYAN_APP_STOPPED_PRIOR") {
        const row = bubble("assistant", "앞 작업을 중지해서 보내지 않았어요.", { state: "waiting" });
        // 파생 ID 글이 서버 대화에 있거나 전송 대기 중이면 이미 다시 보낸 것이다(버튼을 숨긴다).
        // 이전 방식(무작위 ID, 12-01 23:16~23:42 운영)으로 다시 보낸 기록: 원본보다 뒤에 본문이 정확히 같은 글이 있으면 다시 보낸 것으로 본다.
        // 같은 중지로 함께 보류된 뒤 글(본문이 같아도)은 다시 보낸 기록이 아니다.
        const id = resendIdFor(message.requestId), list = detail?.messages || [];
        const held = (item) => item.state === "blocked" && ["RYAN_APP_STOPPED_PRIOR", "RYAN_APP_STOPPED"].includes(item.error);
        // 어떤 원본의 파생 ID로 보낸 글은 그 원본의 재전송일 뿐이다(같은 본문의 다른 보류 글을 다시 보낸 것으로 보지 않는다).
        const derived = new Set(list.map((item) => resendIds.get(item.requestId)).filter(Boolean));
        const legacy = list.slice(list.indexOf(message) + 1)
          .some((item) => item.text === message.text && !held(item) && !derived.has(item.requestId));
        if (id && !legacy && pending?.request_id !== id && !list.some((item) => item.requestId === id)) {
          const line = el("div", "woni-send-status holicii-resend-line");
          line.append(action("다시 보내기", () => resendBlocked(message, id)));
          row.append(line);
        }
        return row;
      }
      if (message.state === "unknown") return bubble("assistant", "결과를 확인하지 못했어요. 자동으로 다시 실행하지 않았으니, 반영 여부를 확인한 뒤 필요하면 다시 보내 주세요.", { state: "failed" });
      if (message.state === "blocked") return bubble("assistant", `시작하지 못했어요(${message.error || "코드 없음"})`, { state: "failed" });
      return bubble("assistant", "작업을 마쳤어요.", { state: "waiting" });
    }
    // 전송 여부가 불명인 대기 글을 지운다(다시 보내지 않고 다음 업무를 보낼 수 있게). 이미 전달됐을 수 있음을 먼저 알린다.
    function dropPending() {
      if (!pending || sending || pendingState !== "uncertain") return;
      if (!globalThis.confirm?.("이 글을 지울까요? 이미 전달됐을 수 있고, 지워도 전달된 업무는 취소되지 않아요.")) return;
      savePending(null);
      notice = "보내던 글을 지웠어요. 이미 전달됐다면 대화 목록에 나타나요."; render(); refresh();
    }
    function pendingShown() {
      if (!pending) return false;
      return pending.chat_id ? pending.chat_id === currentId : currentId === null || currentId === `rchat_${pending.request_id}`;
    }
    // 보이는 내용이 같으면 다시 그리지 않는다: 4초 폴링이 텍스트 선택·포커스를 풀거나 상태 줄을 다시 읽히지 않게.
    let messagesKey = "", shownReply = null, shownActions = "[]";
    function renderMessages() {
      const key = JSON.stringify([currentId, currentId && detail?.id === currentId ? detail.messages : null, detailError,
        pendingShown() && [pending, pendingState, sending], timeLabel(new Date().toISOString()), [...stops], [...resendIds],
        [...actions].map(([id, act]) => [id, act.phase])]);
      if (key === messagesKey && messages.dataset.loaded) { tick(); return; }
      // 블록의 글 입력 칸에 쓰는 동안에는 다시 그리지 않는다(한글 조합이 끊기지 않게). 손을 떼면 다음 확인 때 그린다.
      // 체크·슬라이더·고르기·날짜 칸은 다시 그려도 되고(노드를 재사용하고 초점을 돌려준다), 조작 상태가 바뀌었으면 언제나 그린다.
      const active = document.activeElement;
      const inBlock = !!active && active !== messages && messages.contains?.(active);
      const typing = inBlock && !active.disabled && (active.tagName === "TEXTAREA" ||
        active.tagName === "INPUT" && ["text", "search", "number"].includes(active.type));
      const actionsKey = JSON.stringify([...actions].map(([id, act]) => [id, act.phase]));
      if (typing && messages.dataset.loaded && actionsKey === shownActions) { tick(); return; }
      shownActions = actionsKey;
      messagesKey = key;
      elapsedNodes = []; fileButtons.clear();
      const fileFocus = inBlock ? active.dataset?.file : null;
      const wasAtEnd = atEnd();
      const nodes = [];
      const shown = currentId && detail?.id === currentId ? detail.messages : [];
      // 화면에 실제로 그린 마지막 답(읽음은 이 말풍선이 보일 때만 보낸다).
      shownReply = null;
      const target = stopTarget();
      for (const message of shown) {
        if (pending?.request_id === message.requestId) continue;
        const row = stateRow(message);
        if (message === target) row.append(stopLine(message));
        if (cfg.files && typeof message.reply === "string") { const files = fileRow(message); if (files) row.append(files); }
        nodes.push(bubble("user", message.text, { time: message.at }), row);
        if (typeof message.reply === "string" && at(message.replyAt) > (shownReply ? at(shownReply.at) : 0))
          shownReply = { chat: currentId, at: message.replyAt, node: row, readThrough: detail.readThrough };
      }
      if (currentId === null && !pending) {
        const welcome = el("div", "woni-welcome");
        const face = el("span", "holicii-face holicii-welcome-face", name[0]); face.setAttribute("aria-hidden", "true");
        welcome.append(face, el("strong", "", `${name}에게 어떤 업무를 맡길까요?`), el("p", "holicii-welcome-scope", cfg.intro),
          el("p", "", `이 창에서 시작한 ${name} 대화만 여기에 보여요.`));
        nodes.push(welcome);
      } else if (currentId && detail?.id !== currentId) {
        nodes.push(el("p", "woni-side-note", detailError || "대화를 불러오고 있어요."));
      }
      if (pendingShown()) {
        const outgoing = bubble("user", pending.text);
        const line = el("div", "woni-send-status", pendingState === "sending" ? "전송 중…" : pendingState === "checking" ? "전달됨 · 확인 중…" : uncertainText);
        line.setAttribute("role", "status");
        if (pendingState === "uncertain" && !sending) line.append(action("다시 보내기", sendPending), action("지우기", dropPending));
        outgoing.append(line); nodes.push(outgoing);
      }
      messages.replaceChildren(...nodes);
      // 재사용한 블록 안에 있던 초점(누른 버튼·탭)은 다시 붙인 뒤 돌려준다.
      if (inBlock && active.isConnected && !active.disabled) active.focus?.({ preventScroll: true });
      else if (fileFocus) fileButtons.get(fileFocus)?.focus?.({ preventScroll: true });
      if (wasAtEnd || !messages.dataset.loaded) messages.scrollTop = messages.scrollHeight;
      messages.dataset.loaded = "1";
      tick();
    }
    function render() {
      renderSide();
      if (banner) {
        const offline = connection === "offline";
        const text = offline ? offlineText : connection === "checking" ? checkingText
          : screen !== "ready" ? "화면 잠김 — 화면 작업 불가 · 일반 대화는 할 수 있어요." : "";
        if (banner.textContent !== text) banner.textContent = text;
        banner.hidden = !text; banner.dataset.tone = offline ? "offline" : connection === "checking" ? "checking" : "screen";
      }
      if (sendButton) sendButton.disabled = !!(cfg.health && connection !== "online");
      const summary = (chats || []).find((chat) => chat.id === currentId);
      const title = currentId === null ? "새 업무" : summary?.title || detail?.title || "대화";
      if (subject.textContent !== title) subject.textContent = title;
      const line = notice || (currentId && detailError) || "";
      if (status.textContent !== line) status.textContent = line;
      chipBox.hidden = currentId !== null;
      // 두 에이전트 모두 라이언 권한이라, 어느 쪽에 보내는지 입력창에서도 바로 보이게 한다.
      input.placeholder = currentId === null ? `${name}에게 새 업무를 적어 주세요` : `${name}에게 이 업무 추가 지시`;
      renderMessages();
    }

    // 화면에 그린 마지막 답 말풍선이 끝까지 보이면 그 답의 시각까지 읽음으로 표시한다(라이언원과 같은 표시).
    // 아직 그리지 않은 답이나 화면 밖의 답은 읽음으로 보내지 않는다.
    function atEnd() { return messages.scrollHeight - messages.scrollTop - messages.clientHeight < 80; }
    // 답 말풍선의 끝이 메시지 영역 안에 보이면 끝까지 읽은 것으로 본다(긴 답은 끝까지 내려야 한다).
    // 화면 좌표로 비교한다: offsetTop은 머리글이 있는 바깥 상자 기준이라 스크롤 영역과 어긋난다.
    function replyVisible(node) {
      const box = messages.getBoundingClientRect?.(), rect = node.getBoundingClientRect?.();
      if (!box || !rect) return false;
      return rect.bottom >= box.top && rect.bottom <= box.bottom + 4;
    }
    function markRead() {
      const reply = shownReply;
      if (!api || !dialog.open || document.hidden || drawerOpen || !reply || reply.chat !== currentId || !replyVisible(reply.node)) return;
      const id = reply.chat, through = reply.at, last = at(through);
      if (!last || last <= Math.max(at(reply.readThrough), at(detail?.id === id ? detail.readThrough : ""), readSent.get(id) || 0)) return;
      readSent.set(id, last);
      const current = authEpoch;
      api(`${base}/read`, { method: "POST", body: { chat_id: id, through } }).then((result) => {
        if (current !== authEpoch || typeof result?.readThrough !== "string") return;
        for (const chat of chats || []) if (chat.id === id) {
          chat.readThrough = result.readThrough;
          if (chat.attention === "unread" && at(chat.lastReplyAt) <= at(result.readThrough)) chat.attention = null;
        }
        if (detail?.id === id) detail.readThrough = result.readThrough;
        badge(); if (dialog.open) renderSide();
      }).catch(() => { if (readSent.get(id) === last) readSent.delete(id); });  // 다음 확인 때 다시 보낸다
    }

    function schedule(immediate = false) {
      clearTimeout(timer);
      if (!enabled || document.hidden) return;
      const running = !!pending || (chats || []).some((chat) => ["running", "queued"].includes(chat.state));
      timer = setTimeout(refresh, immediate ? 0 : dialog.open ? 4000 : running ? 6000 : 30000);
    }
    // blocks=1: 이 화면이 공통 블록을 그릴 줄 안다고 알린다(agent-blocks.js가 있을 때만).
    async function readChat(id) { return api(`${base}/chat?id=${encodeURIComponent(id)}${canBlocks ? "&blocks=1" : ""}`); }
    async function refresh() {
      clearTimeout(timer);
      if (!enabled || !api || document.hidden) return;
      if (reading) { again = true; return; }
      reading = true; again = false;
      const current = authEpoch, viewing = viewEpoch, id = dialog.open ? currentId : null;
      try {
        if (cfg.health) await checkHealth(current);
        try {
          const list = await api(base);
          if (current !== authEpoch) return;
          chats = Array.isArray(list?.chats) ? list.chats : []; listError = "";
          settleFromList();
        } catch (error) {
          if (current === authEpoch) { listError = `목록을 불러오지 못했어요. ${describe(error)}`; noteUnavailable(error); }
        }
        if (id) {
          try {
            const data = await readChat(id);
            if (current !== authEpoch) return;
            settleFromDetail(data);
            if (viewing === viewEpoch && currentId === id && data?.id === id && Array.isArray(data.messages)) { detail = data; detailError = ""; }
            // 중지 신호를 보낸 글이 상세에서 끝났으면(비종착이 아니면) "중지하는 중" 상태를 푼다.
            if (data?.id === id && Array.isArray(data.messages))
              for (const message of data.messages)
                if (stops.get(message.requestId) === "stopping" && !["running", "queued"].includes(message.state)) stops.delete(message.requestId);
          } catch (error) {
            if (current === authEpoch) noteUnavailable(error);
            if (current === authEpoch && viewing === viewEpoch) detailError = `대화를 불러오지 못했어요. ${describe(error)}`;
          }
        }
        // 다른 대화에 보낸 이어 지시가 아직 확인 전이면 그 대화도 읽어 확인한다.
        // 새 업무는 목록이 실패해도 그 대화(rchat_<request_id>)의 상세로 접수를 확인한다.
        const target = pending ? pending.chat_id || `rchat_${pending.request_id}` : null;
        const other = dialog.open && target && target !== id ? target : null;
        if (other) {
          try { const data = await readChat(other); if (current === authEpoch) settleFromDetail(data); } catch (_) { /* 다음 확인 때 */ }
        }
      } finally {
        if (current === authEpoch) {
          reading = false;
          badge();
          if (dialog.open) { render(); markRead(); }
          schedule(again);
        }
      }
    }
    document.addEventListener("visibilitychange", () => refresh());
    messages.addEventListener("scroll", () => markRead(), { passive: true });

    function select(id, focus = true) {
      if (id !== null && !chatPattern.test(id)) return;
      if (id !== currentId) {
        if (input.value.trim()) drafts.set(draftKey(currentId), input.value); else drafts.delete(draftKey(currentId));
        input.value = drafts.get(draftKey(id)) || ""; drafts.delete(draftKey(id));
        currentId = id; viewEpoch++; detail = null; detailError = ""; delete messages.dataset.loaded;
        closeViewer();
        blockNodes.clear();  // 블록 노드는 열린 대화의 것만 둔다. 조작 상태(actions)는 남긴다: 돌아왔을 때 같은 ID로만 다시 보내게.
      }
      notice = ""; closeDrawer(false);
      if (!dialog.open) return;
      render();
      if (focus && !touchDevice()) input.focus?.({ preventScroll: true });
      refresh();
    }
    function openPanel() {
      if (dialog.open) return;
      pending = pending || savedPending();
      for (const other of document.querySelectorAll?.(".woni-dialog[open], .gideon-dialog[open]") || []) if (other !== dialog) other.close();
      dialog.showModal();
      render();
      if (!touchDevice()) input.focus?.({ preventScroll: true });
      refresh();
    }

    // 900px 이상이면 목록이 왼쪽에 고정되고, 좁으면 ≡로 여는 서랍이다(원이 창과 같은 style.css 규칙).
    function openDrawer() {
      drawerOpen = true; dialog.dataset.drawer = "open"; menuButton.setAttribute("aria-expanded", "true");
      main.inert = true; renderSide();
      (side.querySelector?.("[aria-current]") || side.querySelector?.("button"))?.focus?.({ preventScroll: true });
    }
    function closeDrawer(returnFocus = true) {
      if (!drawerOpen) return;
      drawerOpen = false; dialog.dataset.drawer = "closed"; menuButton.setAttribute("aria-expanded", "false");
      main.inert = false;
      if (returnFocus) menuButton.focus?.({ preventScroll: true });
      markRead();
    }
    menuButton.addEventListener("click", () => { if (drawerOpen) closeDrawer(); else openDrawer(); });
    scrim.addEventListener("click", () => closeDrawer());
    globalThis.matchMedia?.("(min-width: 900px)")?.addEventListener?.("change", (event) => { if (event.matches) closeDrawer(false); });
    // 목록에서 위·아래 화살표로 항목 사이를 옮긴다.
    side.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      const items = [...(side.querySelectorAll?.("button") || [])], index = items.indexOf(document.activeElement);
      if (index < 0) return;
      event.preventDefault();
      items[Math.min(items.length - 1, Math.max(0, index + (event.key === "ArrowDown" ? 1 : -1)))]?.focus?.();
    });

    open.addEventListener("click", openPanel);
    $(`${agent}-close`).addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => { closeViewer(); closeDrawer(false); viewEpoch++; clearTimeout(ticker); ticker = 0; schedule(); });
    dialog.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.isComposing && drawerOpen) { event.preventDefault(); closeDrawer(); }
    });
    dialog.addEventListener("cancel", (event) => { if (drawerOpen) { event.preventDefault(); closeDrawer(); } });
    for (const [label, text] of chips) {
      chipBox.append(action(label, () => {
        if (!input.value.startsWith(text)) input.value = text + input.value;
        input.focus?.();
        input.setSelectionRange?.(input.value.length, input.value.length);
      }));
    }

    input.addEventListener("compositionstart", () => { composing = true; });
    input.addEventListener("compositionend", () => { composing = false; compositionEndedAt = Date.now(); });
    // 원이 입력창과 같은 규칙: 컴퓨터는 Enter 보내기·Shift+Enter 줄바꿈, 폰은 보내기 버튼. 한글 조합을 끝내는 Enter는 보내지 않는다.
    if (touchDevice() && $(`${agent}-hint`)) $(`${agent}-hint`).textContent = "보내기 버튼으로 보내요";
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const shortcut = event.metaKey || event.ctrlKey;
      if (!shortcut && (event.shiftKey || event.altKey || touchDevice())) return;
      if (event.isComposing || composing || event.keyCode === 229) { if (shortcut) event.preventDefault(); return; }
      event.preventDefault();
      if (shortcut && Date.now() - compositionEndedAt < 80) return;
      form.requestSubmit();
    });
    // 확정 거절이면 문장을 입력창에 돌려놓고, 그 밖의 실패는 전달됐을 수 있어 같은 request_id·같은 본문으로만 다시 보낸다
    // (에이전트가 같은 요청으로 처리한다). 보안 연결 만료(csrf_expired)는 api()가 새 토큰으로 한 번 더 보낸다(같은 ID라 안전하다).
    async function sendPending() {
      if (!pending || sending || !api) return;
      if (blockedOffline()) return;
      const request = pending, current = authEpoch;
      sending = true; pendingState = "sending"; notice = ""; render();
      try {
        const { resend, ...body } = request;
        const result = await api(base, { method: "POST", body });
        if (current !== authEpoch || pending?.request_id !== request.request_id) return;
        pendingState = "checking";
        if (!request.chat_id && currentId === null && !input.value.trim() && chatPattern.test(result?.chatId)) select(result.chatId, false);
      } catch (error) {
        if (current !== authEpoch || pending?.request_id !== request.request_id) return;
        if (refused(error) && request.resend) {
          // 다시 보내기 거절: 초안은 그대로 두고 안내만 띄운다. 원본 버튼이 다시 보여 같은 파생 ID로 다시 시도할 수 있다.
          savePending(null);
          if (request.chat_id === currentId) notice = `다시 보내지 못했어요. ${describe(error)}`;
        } else if (refused(error)) {
          savePending(null);
          // 거절된 글은 보낸 대화의 입력창으로만 돌려준다(다른 대화를 보고 있으면 그 대화 초안에 맡긴다).
          const join = (text) => (text ? `${request.text}\n${text}` : request.text);
          if (draftKey(request.chat_id) === draftKey(currentId)) input.value = join(input.value);
          else drafts.set(draftKey(request.chat_id), join(drafts.get(draftKey(request.chat_id)) || ""));
          notice = `보내지 못했어요. ${describe(error)}`;
        } else { pendingState = "uncertain"; noteUnavailable(error); }  // 안내는 보낸 말풍선 아래 상태 줄에 둔다
      } finally {
        if (current === authEpoch) { sending = false; if (dialog.open) render(); refresh(); }
      }
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (composing) return;
      if (pending || sending) { notice = "이전 업무의 전송 여부를 먼저 확인해 주세요."; render(); return; }
      const text = input.value;
      if (!text.trim()) return;
      if (blockedOffline()) return;
      if (new TextEncoder().encode(text.trim()).length > maxTextBytes) {
        notice = "업무 내용이 너무 길어요(한글 약 2,600자까지). 나눠서 보내 주세요."; render(); return;
      }
      savePending({ request_id: crypto.randomUUID(), text, ...(currentId ? { chat_id: currentId } : {}) });
      input.value = "";
      sendPending();
    });

    function setAvailable(value) { enabled = value; open.hidden = !enabled; badge(); }
    window[cfg.global] = {
      get available() { return enabled; },
      hasDraft() { return !!input.value.trim() || !!pending || drafts.size > 0; },
      async check(call) {
        // 뷰링이: 어떤 호출(목록·상세·전송·중지·읽음·접수 확인)이든 PC 연결 실패(503)를 받으면 바로 끊김으로 본다.
        // 호출 지점마다 따로 처리하지 않아 새 경로가 생겨도 빠지지 않는다.
        api = cfg.health ? (...args) => call(...args).catch((error) => { noteUnavailable(error); throw error; }) : call;
        const current = authEpoch;
        try {
          const data = await api(`${base}?availability=1`);
          if (current !== authEpoch) return;
          setAvailable(!!data?.enabled);
          // 라이언원과 같은 조회 결과: PC 연결이 이미 끊긴 것으로 확인됐으면 health를 기다리지 않고 막는다.
          if (cfg.health && data?.reachable === false) setConnection("offline");
          if (enabled) { pending = savedPending(); refresh(); }
        } catch (_) { if (current === authEpoch) setAvailable(false); }
      },
      // 잠그면 회사 대화와 전송 대기분(sessionStorage)까지 지운다.
      lock() {
        authEpoch++; viewEpoch++; clearTimeout(timer); reading = false; again = false;
        setAvailable(false); closeDrawer(false); closeViewer(); fileButtons.clear();
        if (dialog.open) dialog.close();
        chats = null; detail = null; currentId = null; listError = detailError = notice = "";
        savePending(null); pendingState = "uncertain"; sending = false; readSent.clear(); drafts.clear();
        stops.clear(); resendIds.clear(); blockNodes.clear(); actions.clear(); clearTimeout(ticker); ticker = 0; elapsedNodes = [];
        connection = "checking"; screen = "ready"; if (banner) { banner.hidden = true; banner.textContent = ""; }
        input.value = ""; messages.replaceChildren(); delete messages.dataset.loaded; messagesKey = ""; shownActions = "[]"; side.replaceChildren(); sideKey = "";
        status.textContent = ""; subject.textContent = ""; badge();
      },
    };
  }

  mountAgent({ key: "holicii", name: "홀릭이", base: "/api/holicii", global: "SessionholicHolicii",
    unavailable: "HOLICII_UNAVAILABLE", unavailableText: "홀릭이에 연결하지 못했어요.",
    intro: "썸머홀릭 국내 운영 · 외부채널·행사·가격·재고 · 라이언 권한으로 실행해요.",
    chips: [["외부채널 MD", "외부채널 MD 업무: "], ["이번 주 행사", "이번 주 행사 일정과 진행 상황을 정리해 줘."],
      ["가격·재고 확인", "가격·재고 확인: "]] });
  mountAgent({ key: "beuring", name: "뷰링이", base: "/api/beuring", global: "SessionholicBeuring", health: true, files: true,
    unavailable: "BEURING_UNAVAILABLE", unavailableText: "뷰링이 PC에 연결하지 못했어요.",
    intro: "BEAULINK PC · 글로벌·끌리메 아마존·이카운트 · 라이언 권한으로 실행해요.",
    chips: [["아마존 광고 점검", "아마존 광고 성과를 점검해 줘: "], ["브랜드 매출", "이번 주 브랜드별 매출을 정리해 줘."],
      ["이카운트 조회", "이카운트 조회: "]] });
})();
