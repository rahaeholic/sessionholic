// The first screen: what waits for an answer, what is running, pinned work, what just finished,
// and the remaining usage. One list; everything else is found by name (찾기).
// It draws into the board's own list with the board's own cards (app.js card/updateCard), so
// their menus, swipes, drag to a split pane and keys work here as anywhere.
(() => {
  const ui = { finding: false, recent: false, bots: false, windows: [], windowsAt: 0, windowsBusy: false,
    asked: new Map(), rows: new Map(), sections: new Map(), found: null, findTimer: null, sheet: null, usage: null };
  const RECENT_HOURS = FINISHED_SECONDS / 3600;
  const WINDOWS_MS = 20000, FIND_WAIT_MS = 250;
  const seconds = () => state.snapshot?.serverTime || Date.now() / 1000;

  // --- Who and where -------------------------------------------------------------
  function byBot(s) {
    const category = sessionCategoryOf(s);
    return category === "gideon" || category === "bot" || !!s.parentSessionId || category === "agent" && originOf(s) !== "unknown";
  }
  function openedByText(s) {
    if (s.openedBy) return s.openedBy;
    if (sessionCategoryOf(s) === "gideon") return "기디언";
    const bot = botNameOf(s);
    if (bot) return bot;
    const origin = originOf(s);
    return origin === "human" ? "직접" : origin === "agent" ? s.initiatorName || "에이전트" : "";
  }
  function accountText(s) { return sessionAccountMark(s).text; }
  function timeText(at, now) {
    const day = kstDayName(at * 1000, now * 1000), time = kstDate(at * 1000).time;
    return day === "오늘" ? time : `${day} ${time}`;
  }
  // The question itself, read once for each change of a waiting session.
  function questionText(s) {
    const key = `${s.key}|${s.updatedAt || 0}`, kept = ui.asked.get(s.key);
    const live = state.chats.get(chatKey(sourceOf(s)))?.data?.prompt?.question;
    if (live) return cardLine(live);
    if (kept?.key === key && !(kept.retryAt <= Date.now())) return kept.text;
    ui.asked.set(s.key, { key, text: kept?.text || "" });
    api("/api/chat/state", { method: "POST", body: { source: sourceOf(s) } }).then((data) => {
      if (ui.asked.get(s.key)?.key !== key) return;
      ui.asked.set(s.key, { key, text: cardLine(data?.prompt?.question) });
      if (state.authenticated) render();
    }).catch(() => { if (ui.asked.get(s.key)?.key === key) ui.asked.get(s.key).retryAt = Date.now() + 30000; });
    return kept?.text || "";
  }

  // --- Rows ------------------------------------------------------------------------
  function sessionRow(s, now, kind) {
    let row = ui.rows.get(s.key);
    if (!row || row.dataset.sourceKey !== chatKey(sourceOf(s))) {
      row = card(s);
      row.card.homeLine = el("span", "home-line");
      row.card.homeAccount = accountMark(); row.card.homeText = el("span");
      row.card.homeLine.append(row.card.homeAccount, row.card.homeText);
      row.card.homeAsk = el("span", "home-ask");
      row.card.append(row.card.homeAsk, row.card.homeLine);
      ui.rows.set(s.key, row);
    }
    updateCard(row.card, s, now);
    const who = openedByText(s), unread = sessionUnread(s, now);
    const asked = kind === "ask" ? questionText(s) || "답을 기다리며 멈춰 있어요." : "";
    const line = [who && (who === "직접" ? "직접 열었어요" : `${who} 작업`),
      kind === "recent" ? `${timeText(s.updatedAt || now, now)}에 멈춤` : "",
      kind === "pinned" ? cardBadge(s)[0] : "", s.handedTo ? "다른 계정에서 이어서 하는 중" : "", s.stale ? "마지막 확인 기준" : ""].filter(Boolean).join(" · ");
    setText(row.card.homeAsk, asked); row.card.homeAsk.hidden = !asked;
    writeAccountMark(row.card.homeAccount, sessionAccountMark(s));
    setText(row.card.homeText, line);
    row.card.dataset.home = kind;
    setClass(row.card, "is-unread", unread && kind !== "ask");
    return row;
  }
  function botRequestRow(group) {
    const row = button("", "home-row", () => selectBotRequest(group.key));
    row.dataset.botRequestKey = group.key;
    row.append(el("span", "home-row-title", botLabel(group.latest.title)),
      el("span", "home-line", [botLabel(group.latest.botName), BOT_STATUS[group.latest.status] || "상태 미확인"].join(" · ")));
    return row;
  }
  function section(key, title, count) {
    let node = ui.sections.get(key);
    if (!node) {
      node = el("section", "group home-section");
      node.dataset.homeSection = key;
      node.head = el("h2", "home-head");
      node.count = el("span", "home-count");
      node.box = el("div", "home-box");
      if (title) { node.head.append(el("span", null, title), node.count); node.append(node.head); }
      node.append(node.box);
      ui.sections.set(key, node);
    }
    setText(node.count, count ?? "");
    return node;
  }
  function fold(node, key, label, note, rows) {
    let toggle = node.toggles?.get(key);
    if (!toggle) {
      toggle = button("", "home-row home-fold", () => { ui[key] = !ui[key]; render(); });
      toggle.dataset.fold = key;
      toggle.label = el("span", "home-row-title"); toggle.sub = el("span", "home-line");
      toggle.append(toggle.label, toggle.sub);
      (node.toggles ||= new Map()).set(key, toggle);
    }
    setText(toggle.label, label); setText(toggle.sub, note); toggle.sub.hidden = !note;
    toggle.setAttribute("aria-expanded", String(ui[key]));
    // Closed, its cards are not in the page: the arrow keys never enter a closed fold.
    return [toggle, ...(ui[key] ? rows() : [])];
  }

  // --- Windows waiting outside the session list (waiting_windows.py) ------------------
  function windowGroups(sessions) {
    const shown = new Set(sessions.filter((s) => groupOf(s) === "needs_input").flatMap((s) => [s.sessionId, s.id].filter(Boolean)));
    const groups = new Map();
    for (const item of ui.windows) {
      if (item.session && shown.has(item.session)) continue;
      const key = item.kind === "trust" ? `trust|${item.bot || ""}` : `${item.kind}|${item.bot || ""}|${item.agent || ""}|${item.fingerprint}`;
      if (!groups.has(key)) groups.set(key, { key, items: [] });
      groups.get(key).items.push(item);
    }
    return [...groups.values()];
  }
  function windowName(item) {
    const agent = item.agent === "claude" ? "클로드 " : item.agent === "codex" ? "코덱스 " : "";
    return item.bot ? `${item.bot} 창` : `이름 없는 ${agent}창`;
  }
  function windowQuestion(item, count) {
    if (item.kind === "trust")
      return `새 폴더를 믿고 시작할지 물으며 멈춰 있어요.${count > 1 ? " 같은 물음이라 한 번에 답할 수 있어요." : ""}`;
    return item.kind === "permission" ? "권한을 허용할지 물으며 멈춰 있어요." : item.question || "답을 고르라며 멈춰 있어요.";
  }
  function windowRow(group) {
    const { items } = group, first = items[0], many = items.length > 1;
    const row = el("div", "home-row home-asking");
    row.append(el("h3", "home-row-title", many ? `${windowName(first)} ${items.length}개` : windowName(first)),
      el("p", "home-ask", windowQuestion(first, items.length)));
    const actions = el("div", "home-actions");
    if (first.kind === "trust") {
      actions.append(button(many ? `${items.length}개 모두 믿기` : "믿기", "primary", () => openWindows(items, "trust")));
      actions.append(button(many ? "하나씩 보기" : "자세히 보기", "secondary", () => openWindows(items, "each")));
    } else if (first.board && !many) actions.append(button("열어서 답하기", "primary", () => openWindow(first)));
    else actions.append(button("하나씩 보기", "secondary", () => openWindows(items, "each")));
    actions.append(button("창 닫기", "secondary", () => openWindows(items, "close")));
    row.append(actions);
    return row;
  }
  async function openWindow(item) {
    let terminal = state.terminals.find((row) => row.id === item.id && !row.closed);
    if (!terminal) { await refreshTerminals(); terminal = state.terminals.find((row) => row.id === item.id && !row.closed); }
    if (!terminal) { toast("이 창은 이미 닫혔어요."); loadWindows(true); return; }
    closeSheet("windows-dialog");
    openTerminal(terminal);
  }
  async function loadWindows(force = false) {
    if (ui.windowsBusy || !state.authenticated || ui.unsupported || document.hidden || networkOffline() ||
        window.SessionholicWorkspace?.embedded || !force && Date.now() - ui.windowsAt < WINDOWS_MS) return;
    ui.windowsBusy = true; ui.windowsAt = Date.now();
    try {
      const data = await api("/api/waiting-windows");
      const windows = Array.isArray(data?.windows) ? data.windows : [];
      if (JSON.stringify(windows) !== JSON.stringify(ui.windows)) { ui.windows = windows; render(); }
    } catch (err) {
      if (err.status === 404) ui.unsupported = true; // An older server: the rest of the screen stands.
    } finally { ui.windowsBusy = false; }
  }
  // The sheet names every window and folder before anything is sent; its button is the answer.
  function openWindows(items, mode) {
    ui.sheet = { mode, busy: false, rows: items.map((item) => ({ item, said: "" })) };
    drawWindows();
    setText($("windows-status"), "");
    sheet("windows-dialog").open();
  }
  function drawWindows() {
    const view = ui.sheet;
    if (!view) return;
    const left = view.rows.filter((row) => !row.said), count = left.length, trust = view.rows[0]?.item.kind === "trust";
    setText($("windows-title"), view.mode === "trust" ? "이 폴더들을 믿을까요?" : view.mode === "close" ? "이 창을 닫을까요?" : "하나씩 보기");
    setText($("windows-note"), view.mode === "close" ? `닫으면 이 창에서 멈춰 있던 작업은 시작하지 않아요. 폴더와 파일은 그대로예요.${view.rows[0]?.item.bot ? ` ${view.rows[0].item.bot}이 같은 작업을 새 창으로 다시 열 수는 있어요.` : ""}`
      : trust ? "믿으면 폴더 안의 설정과 명령이 실행될 수 있고, 멈췄던 작업이 바로 시작돼요. 저장소를 묻는 창은 저장소 전체를 믿게 돼요."
        : "창을 열면 물음을 그대로 볼 수 있어요.");
    $("windows-list").replaceChildren(...view.rows.map((row) => {
      const { item } = row, node = el("section", "windows-item");
      const place = String(item.repository || item.folder || "").split("/").filter(Boolean).pop();
      node.append(el("h3", null, item.title || [place, windowName(item)].filter(Boolean).join(" · ")));
      if (item.kind === "trust") {
        const facts = el("dl");
        for (const [name, value] of [["폴더", item.folder], ["저장소", item.repository !== item.folder && item.repository]])
          if (value) facts.append(el("dt", null, name), el("dd", null, value));
        node.append(facts);
        if (item.warnings?.length) node.append(el("p", "windows-warning", "이 폴더에는 묻지 않고 실행되는 설정이나 추가 기능이 있어요."));
      } else node.append(el("p", "home-ask", windowQuestion(item, 1)));
      if (item.since) node.append(el("p", "home-line", `${timeText(item.since, seconds())}부터`));
      if (row.said) { node.append(el("p", "windows-said", row.said)); return node; }
      if (view.mode === "each") {
        const actions = el("div", "home-actions");
        if (item.kind === "trust") actions.append(button("믿기", "primary", () => runWindows([row], "trust")));
        if (item.board) actions.append(button("창 열기", "secondary", () => openWindow(item)));
        actions.append(button("창 닫기", "secondary", () => runWindows([row], "close")));
        for (const action of actions.children) action.disabled = view.busy;
        node.append(actions);
      }
      return node;
    }));
    const all = $("windows-all");
    all.hidden = view.mode === "each" || !count;
    all.disabled = view.busy;
    setClass(all, "danger", view.mode === "close");
    setText(all, view.busy ? "보내는 중…" : view.mode === "close" ? (count > 1 ? `${count}개 모두 닫기` : "창 닫기") : count > 1 ? `${count}개 모두 믿기` : "믿기");
    setText($("windows-cancel"), count && !view.rows.some((row) => row.said) ? "돌아가기" : "닫기");
  }
  // One window at a time. The server reads each screen again and sends only to the same question
  // for the same folder; the first one it cannot confirm stops the rest.
  async function runWindows(rows, action) {
    const view = ui.sheet;
    if (!view || view.busy) return;
    view.busy = true; drawWindows();
    let done = 0;
    for (const row of rows) {
      let stop = true;
      try {
        const { status } = await api("/api/waiting-windows", { method: "POST", timeout: 30000, csrfRetry: false,
          body: { action, id: row.item.id, fingerprint: row.item.fingerprint, folder: row.item.folder } });
        row.said = { trusted: "믿는다고 답했어요.", closed: "창을 닫았어요." }[status] || "보냈지만 창이 넘어간 것은 확인하지 못했어요. 창을 확인해 주세요.";
        stop = !["trusted", "closed"].includes(status);
        if (!stop) done += 1;
      } catch (err) {
        row.said = err.message || "보내지 못했어요.";
        stop = err.data?.code !== "window_changed" && err.code !== "window_changed"; // Nothing was sent there: the next ones still stand.
      }
      if (ui.sheet !== view) break;
      drawWindows();
      if (stop) break;
    }
    view.busy = false;
    if (ui.sheet === view) {
      drawWindows();
      setText($("windows-status"), `${rows.length}개 중 ${done}개를 ${action === "close" ? "닫았어요" : "믿는다고 답했어요"}.${done < rows.length ? " 나머지에는 보내지 않았거나 확인이 필요해요." : ""}`);
    }
    loadWindows(true);
  }

  // --- Usage --------------------------------------------------------------------------
  function usageNote(account, now) {
    const chip = usageAccountState(account, now)[0], reset = Date.parse(account.weekly?.resetsAt || "");
    const parts = [];
    if (["runout", "empty", "save", "gain"].includes(account.state) || account.status === "stale") parts.push(chip);
    const first = usageFirst(account, now), told = usageDeadlines(state.usage).some((item) => item.alert && item.account === account.id && item.name === first?.name);
    if (first && !told) parts.push([`${first.name} `, usageUntil(first.until, "만료", now)]);
    for (const item of usageDeadlines(state.usage)) if (item.alert && item.account === account.id) parts.push([`${usageDeadlineAction(item)}, `, usageUntil(Date.parse(item.until), "만료", now)]);
    for (const row of account.scoped || []) if (Number.isFinite(row.remaining)) parts.push(`${row.label} 몫 ${row.remaining}% 남음`);
    if (account.parts?.duet > 0) parts.push(`듀엣이 ${account.parts.duet}% 씀`);
    const credit = usageCreditLimit(account.freeCredit?.week, now), day = usageCreditLimit(account.freeCredit?.day, now);
    if (credit && !credit.passed && !account.freeCredit.otherAccount) {
      parts.push(`듀엣 크레딧 ${usageMoney(credit.left)} 남음${account.freeCredit.old ? " · 오래된 값" : ""}`);
      if (credit.left && day && !day.passed && !day.left) parts.push(["크레딧 24시간 한도 다 씀", ...(day.at ? [", ", usageUntil(day.at, "초기화", now)] : [])]);
    } else if (["login_required", "check_needed"].includes(account.freeCredit?.status)) parts.push(`듀엣 크레딧 ${USAGE_CREDIT_STATUS[account.freeCredit.status]}`);
    if (Number.isFinite(account.fiveHour?.remaining) && account.fiveHour.remaining < 30) parts.push(`5시간 한도 ${account.fiveHour.remaining}% 남음`);
    if (account.kind === "codex" && account.credits && Number(String(account.credits).replace(/,/g, "")) !== 0) parts.push(`크레딧 ${account.credits}`);
    if (reset > now && (reset - now < 86400000 || account.scoped?.length))
      parts.push(usageUntil(reset, "주간 초기화", now));
    return parts.flatMap((part, index) => index ? [" · ", part].flat() : part);
  }
  function usageRow(name, left, tone, note) {
    const row = button("", "home-row home-usage-row", openUsage);
    row.setAttribute("aria-haspopup", "dialog");
    const track = el("span", "home-usage-bar"), fill = el("i", tone);
    if (fill.style) fill.style.width = `${left}%`;
    track.append(fill);
    row.append(el("span", "home-usage-name", name), track, el("strong", null, `${left}%`));
    if (note.length) { const line = el("span", "home-line"); line.append(...note); row.append(line); }
    return row;
  }
  function drawUsage() {
    const box = ui.usage ||= Object.assign(el("section", "home-usage"), { id: "home-usage" });
    const data = state.usage, now = Date.now();
    const accounts = Array.isArray(data?.accounts) ? data.accounts : [];
    const providers = data?.available && Array.isArray(data.providers) ? data.providers : [];
    box.hidden = !accounts.length && !providers.length;
    const revision = JSON.stringify([accounts, accounts.length ? 0 : providers, Math.floor(now / 600000), data?.deadlines, state.usagePassed]);
    if (box.revision === revision) return box;
    box.revision = revision;
    const head = el("h2", "home-head"), list = el("div", "home-box");
    head.append(el("span", null, "남은 사용량"), el("span", "home-count", "이번 주"));
    if (accounts.length) for (const account of accounts) {
      if (!account.weekly) {
        const row = button("", "home-row home-usage-none", openUsage);
        let line = `${account.name}: ${usageAccountState(account, now)[0]}`;
        if (account.kind === "api" && !account.apiCredit) line = `${account.name}는 잔액을 읽지 못해요.`;
        if (Number.isFinite(account.apiCredit?.left_usd)) {
          line = `${account.name} · 무료 ${usageMoney(account.apiCredit.left_usd)} 남음${account.apiCredit.old ? " (이전 값)" : ""}`;
        }
        row.append(el("span", "home-line", line));
        list.append(row);
        continue;
      }
      const left = Math.max(0, Math.min(100, account.weekly.remaining));
      const tone = usageAccountState(account, now)[1] === "red" || left < 15 ? "bad" : usageAccountState(account, now)[1] === "orange" || left < 40 ? "mid" : "ok";
      list.append(usageRow(account.name, left, tone, usageNote(account, now)));
    } else for (const item of providers) {
      const left = Number.isFinite(item.remaining) ? Math.max(0, Math.min(100, item.remaining)) : null;
      if (left === null) { const row = button("", "home-row home-usage-none", openUsage); row.append(el("span", "home-line", `${item.label || item.short}: 못 읽음`)); list.append(row); }
      else list.append(usageRow(item.label || item.short, left, left < 15 ? "bad" : left < 40 ? "mid" : "ok", []));
    }
    box.replaceChildren(head, list);
    return box;
  }
  // The first read finds the usage still out of the page, and the rows without its account names.
  function usageRead() {
    const names = JSON.stringify((state.usage?.accounts || []).map((account) => [account.id, account.name]));
    const renamed = names !== (ui.accountNames || "[]");
    ui.accountNames = names;
    if (!drawUsage().hidden && !ui.usage.isConnected || renamed) render();
  }
  // Beside the list while no conversation is open; under the list otherwise (and on a phone).
  function emptyPane() {
    if (phoneLayout() || window.SessionholicWorkspace?.managed?.() || window.SessionholicWorkspace?.embedded) return false;
    const detail = $("detail"), usage = drawUsage();
    if (usage.hidden) return false;
    if (detail.children.length !== 1 || detail.children[0] !== usage) detail.replaceChildren(usage);
    // Left from a conversation whose terminal was open: that mode shows only the terminal's parts.
    for (const mode of ["is-terminal-mode", "is-reading"]) setClass(detail, mode, false);
    return true;
  }
  function usageBeside() {
    return !state.selected && !state.selectedBotRequest && !state.terminalVisible && !state.launcherWorkspace && emptyPane();
  }

  // --- The screen ---------------------------------------------------------------------
  function drawDown(now) {
    const box = $("home-down"), down = (state.snapshot?.hosts || []).filter((host) => !host.ok && host.error); // Not read yet after a restart is not a lost device.
    const text = down.length ? `${down.map((host) => host.label || host.name).join(", ")} 연결이 끊겼어요.${down.length === 1 && down[0].fetchedAt ? ` 마지막 확인 ${ago(down[0].fetchedAt, now)}` : ""}` : "";
    setText(box, text); box.hidden = !text;
  }
  function placeHome(nodes) {
    const box = $("groups"), pane = $("task-list-pane"), scroll = pane?.scrollTop, active = document.activeElement;
    if (box.getAttribute?.("aria-busy") !== "false") box.setAttribute?.("aria-busy", "false");
    placeChildren(box, nodes);
    if (active && active !== document.activeElement && box.contains?.(active)) active.focus?.({ preventScroll: true });
    if (typeof scroll === "number" && pane.scrollTop !== scroll) pane.scrollTop = scroll;
  }
  function drawHome(sessions, now) {
    const listed = sessions.filter((s) => !sessionRemoved(s) && !gideonHidden(s));
    const requests = state.botRequests?.loaded ? botGroups(state.botRequests.requests).filter((group) => !botGroupSession(group) && !botRequestStale(group.latest)) : [];
    const status = (group) => BOT_STATUS[group.latest.status];
    const groups = { ask: [], run: [], bots: [], pinned: [], recent: [] };
    for (const s of listed) {
      const group = groupOf(s, now);
      if (group === "needs_input") groups.ask.push(s);
      else if (group === "working") groups[byBot(s) ? "bots" : "run"].push(s);
      else if (sessionPinned(s)) groups.pinned.push(s);
      else if (group === "finished" && !byBot(s)) groups.recent.push(s);
    }
    for (const key of ["ask", "run", "bots", "pinned"]) groups[key].sort(titleOrder);
    groups.recent.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    const windows = windowGroups(sessions);
    const askRequests = requests.filter((group) => status(group) === "답변 필요"), runRequests = requests.filter((group) => status(group) === "진행 중");
    const nodes = [], fill = (node, rows) => { placeChildren(node.box, rows); nodes.push(node); };

    const asks = groups.ask.length + windows.length + askRequests.length, ask = section("ask", "답할 것", asks);
    const windowKey = JSON.stringify(windows);
    if (ask.windowKey !== windowKey) { ask.windowKey = windowKey; ask.windowRows = windows.map(windowRow); }
    fill(ask, asks ? [...groups.ask.map((s) => sessionRow(s, now, "ask")), ...askRequests.map(botRequestRow), ...ask.windowRows]
      : [ask.none ||= el("p", "home-none", "지금 답할 것이 없어요.")]);

    const run = section("run", "돌고 있는 것", groups.run.length), bots = groups.bots.length + runRequests.length;
    fill(run, [...groups.run.map((s) => sessionRow(s, now, "run")),
      ...(bots ? fold(run, "bots", `봇 작업 ${bots}개`, "", () => [...groups.bots.map((s) => sessionRow(s, now, "run")), ...runRequests.map(botRequestRow)])
        : groups.run.length ? [] : [run.none ||= el("p", "home-none", "지금 돌고 있는 작업이 없어요.")])]);

    if (groups.pinned.length) fill(section("pinned", "고정한 작업", groups.pinned.length), groups.pinned.map((s) => sessionRow(s, now, "pinned")));
    if (groups.recent.length) {
      const recent = section("recent", "", null);
      fill(recent, fold(recent, "recent", `최근 끝난 것 ${groups.recent.length}개`, `${RECENT_HOURS}시간 안에 끝났거나 쉬는 작업이에요.`,
        () => groups.recent.map((s) => sessionRow(s, now, "recent"))));
    }
    const beside = usageBeside(), usage = drawUsage();
    if (!beside && !usage.hidden) nodes.push(usage);
    placeHome(nodes);
    for (const [key, row] of ui.rows) if (!row.isConnected) ui.rows.delete(key);
  }
  // The private overlay's hidden records, when it is installed.
  function gideonHidden(s) { return typeof gideonListHidden === "function" && gideonListHidden(s, state.snapshot); }

  // --- 찾기 -----------------------------------------------------------------------------
  function asking() {
    return ui.finding && (!!state.search || !!state.phaseFilter || state.showRemoved || state.showOld || Object.values(state.filters).some(Boolean));
  }
  function drawFound(sessions, now) {
    usageBeside();
    const found = ui.found?.places;
    const base = sessions.filter((s) => matches(s, now, { phase: false, category: false, old: !!state.search || state.showOld, bots: true, gone: !!state.search, named: !!found?.has(rowKey(s)) }));
    const shown = state.phaseFilter ? base.filter((s) => groupOf(s, now) === state.phaseFilter) : base;
    renderCounts(base); renderFilters(sessions, sessions);
    if (typeof taskShortcuts === "function" && $("filter-dialog")?.open) taskShortcuts(shown);
    const requests = state.search && !state.phaseFilter && state.botRequests?.loaded ? shownBotGroups().filter((group) => !botGroupSession(group)) : [];
    if (shown.length || !requests.length) renderGroups(shown, now); else placeChildren($("groups"), []);
    if (requests.length) {
      const node = section("requests", "봇 요청", requests.length);
      placeChildren(node.box, requests.map(botRequestRow));
      $("groups").append(node);
    }
    // Two conversations can share one id; the list opens only one of them, so the other is named here.
    const listed = new Set(sessions.map(rowKey)), narrowed = !!state.phaseFilter || Object.values(state.filters).some(Boolean);
    const twins = narrowed ? [] : (ui.found?.rows || []).filter((row) => !listed.has(rowKey(row)));
    if (twins.length) {
      const node = section("twins", "여기서 열 수 없는 기록", twins.length);
      placeChildren(node.box, twins.map((row) => {
        const item = el("div", "home-row");
        const line = el("span", "home-line"), mark = accountMark();
        writeAccountMark(mark, sessionAccountMark(row));
        line.append(mark, el("span", null, `${row.hostLabel || row.host} · 같은 번호의 다른 대화가 있어요.`));
        item.append(el("span", "home-row-title", row.title || "제목 없는 작업"), line);
        return item;
      }));
      $("groups").append(node);
    }
    const older = ui.found, status = $("find-status");
    const text = older?.busy ? "이전 기록도 찾고 있어요…" : older?.error || `${shown.length + requests.length + twins.length}개 찾았어요.${older?.next ? " 더 오래된 것이 있어요." : ""}`;
    if (older && (older.next || older.error)) {
      const more = ui.more ||= button("", "secondary home-more", () => { const run = ui.found; if (run && !run.busy) { readOlder(); render(); } });
      setText(more, older.busy ? "찾는 중…" : older.error ? "다시 찾기" : "더 오래된 것 보기"); more.disabled = !!older.busy;
      $("groups").append(more);
    }
    setText(status, text); status.hidden = false;
  }
  // Older work is not all in the list: its names are searched on the board, a page at a time,
  // and 더 보기 goes on to the last one.
  function searchOlder() {
    const text = state.search.trim().slice(0, 100);
    if ((ui.found?.text || "") === text) return;
    clearTimeout(ui.findTimer);
    if (!text) { ui.found = null; placeFound([]); return; }
    ui.found = { text, rows: [], places: new Map(), next: "", busy: true };
    ui.findTimer = setTimeout(() => readOlder(), FIND_WAIT_MS);
  }
  // `again` reads as many as were shown from the start: the board's list marks changed.
  async function readOlder(again = false) {
    const run = ui.found, wanted = again ? run?.rows.length || 0 : 0;
    if (!run || again && run.busy) return;
    const next = again ? { rows: [], places: new Map(), next: "" } : { rows: [...run.rows], places: run.places, next: run.next };
    run.busy = true; run.error = "";
    try {
      let version;
      do {
        const place = `q:${next.next}:${run.text}`, data = await api(retainedPath(place));
        if (ui.found !== run) return;
        for (const row of data.sessions || []) { next.rows.push(row); next.places.set(rowKey(row), place); }
        next.next = data.nextCursor || null; version = data.displayVersion;
      } while (next.next && next.rows.length < wanted);
      Object.assign(run, next);
      placeFound(run.rows, version);
    } catch (err) {
      if (ui.found === run && !err.unauthorized && !err.staleAuth) run.error = "이전 기록을 다 찾지는 못했어요. 다시 찾아 주세요.";
    } finally {
      if (ui.found === run) { run.busy = false; if (state.authenticated) render(); }
    }
  }
  const rowKey = (row) => JSON.stringify([row.host, row.agent, row.agent === "claude" && row.sessionId || row.id]);
  // The found rows join the list the way an older page does; an open one stays listed.
  function placeFound(rows, version = state.snapshot?.retainedDisplayVersion) {
    const open = selectedSession(), before = state.retainedPage, places = ui.found?.places;
    const kept = open ? (before?.rows || []).filter((row) => rowKey(row) === rowKey(open) && !rows.some((item) => rowKey(item) === rowKey(row))) : [];
    const all = [...rows, ...kept];
    // A changed list reads the same search again; a new window reads the page its row is on.
    const after = ui.found ? `q::${ui.found.text}` : open && before?.placeOf?.(open) || before?.after;
    state.retainedPage = all.length && after ? { after, back: [], rows: all, next: null, version,
      ...(ui.found ? { reload: () => readOlder(true), placeOf: (row) => places.get(rowKey(row)) } : {}) } : null;
  }
  function find(open = !ui.finding) {
    ui.finding = open;
    $("find-panel").hidden = !open;
    $("find-open").setAttribute("aria-expanded", String(open));
    setText($("find-open"), open ? "찾기 닫기" : "찾기");
    if (!open) {
      state.search = ""; state.phaseFilter = ""; $("search").value = "";
      if (state.historySearch?.mode) $("search-body")?.click();
      resetFilters();
    } else render();
  }

  function render() { if (state.authenticated && state.snapshot) window.requestAnimationFrame(() => { if (state.snapshot) draw(allSessions(), seconds()); }); }
  function draw(sessions, now) {
    if (window.SessionholicWorkspace?.embedded) return false;
    drawDown(now);
    if (ui.finding) { renderRecoveries(sessions); searchOlder(); } else if (ui.found) searchOlder();
    if (asking()) drawFound(sessions, now);
    else {
      $("find-status").hidden = true;
      if (ui.finding) { renderCounts(sessions.filter((s) => matches(s, now, { phase: false, category: false, bots: true }))); renderFilters(sessions, sessions); }
      if (!sessions.length) { usageBeside(); renderGroups([], now); }
      else drawHome(sessions, now);
    }
    if (state.selectedBotRequest && !selectedSession()) {
      const group = botGroupFor(state.selectedBotRequest);
      if (group) drawBotRequest(group);
      else { state.selectedBotRequest = null; $("detail").replaceChildren(); setDetailShown(false); navigateView("list", true); }
    }
    loadWindows();
    return true;
  }
  // The board's name goes back to the first screen: beside the list that is the usage again.
  function goHome() {
    if (ui.finding) find(false);
    if (phoneLayout() || window.SessionholicWorkspace?.managed?.() || !state.selected && !state.selectedBotRequest) return false;
    stopChatPolling();
    setDetailShown(false);
    state.selected = null; state.selectedBotRequest = null; state.detailFor = null; state.detailRevision = null; state.detailRun += 1;
    $("detail").replaceChildren(); $("detail").dataset.key = "";
    navigateView("list", true);
    render();
    return true;
  }
  // [ ] step from section to section; its first card (or button) takes the focus.
  function stepSection(step) {
    const nodes = [...$("groups").children].filter((node) => node.querySelector?.("button"));
    if (!nodes.length) return;
    const at = nodes.findIndex((node) => node.contains(document.activeElement));
    const next = nodes[at < 0 ? (step > 0 ? 0 : nodes.length - 1) : (at + step + nodes.length) % nodes.length];
    (next.querySelector(".card") || next.querySelector("button"))?.focus();
  }
  window.SessionholicHome = { render: draw, emptyPane, drawUsage, usageRead, find, finding: () => ui.finding, goHome, stepSection,
    openWindows, runWindows, loadWindows, byBot, openedByText, accountText, windowGroups, ui };

  window.addEventListener("DOMContentLoaded", () => {
    setText($("home-title"), INSTANCE.shortName);
    $("find-open").addEventListener("click", () => { find(); if (ui.finding) $("search").focus({ preventScroll: true }); });
    $("search").addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault(); event.stopPropagation();
      find(false); $("find-open").focus({ preventScroll: true });
    });
    $("home-down").addEventListener("click", () => { openSettings(); $("board-status").open = true; $("board-status").scrollIntoView?.({ block: "start" }); });
    $("windows-close").addEventListener("click", () => closeSheet("windows-dialog"));
    $("windows-cancel").addEventListener("click", () => closeSheet("windows-dialog"));
    $("windows-dialog").addEventListener("cancel", (event) => { event.preventDefault(); closeSheet("windows-dialog"); });
    $("windows-all").addEventListener("click", () => {
      const view = ui.sheet;
      if (view && view.mode !== "each") runWindows(view.rows.filter((row) => !row.said), view.mode);
    });
    setInterval(() => loadWindows(), WINDOWS_MS);
    // Crossing the phone width moves the usage between the list and its own column.
    window.matchMedia?.("(max-width: 700px)")?.addEventListener?.("change", () => {
      if (!state.authenticated || !state.snapshot) return;
      if (phoneLayout() && $("detail").children[0] === ui.usage) $("detail").replaceChildren();
      window.requestAnimationFrame(() => draw(allSessions(), seconds()));
    });
  });
})();
