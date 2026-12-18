"use strict";

// ACP 채팅 창 headless 점검(선택 실행). tests/acp_chat_preview_fixture.py를 띄우고 실제 web/을 Chromium으로 돌린다.
// 모델·어댑터·계정 호출 없음. Playwright가 없으면 건너뛴다.
//
//   python3 tests/acp_chat_preview_fixture.py --port 8795 --state-dir <dir> &
//   ACP_QA_URL=http://127.0.0.1:8795/ ACP_QA_STATE=<dir> ACP_QA_SHOTS=<dir> node tests/acp_chat_browser.cjs
//   (PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH로 브라우저를, NODE_PATH로 playwright 위치를 줄 수 있다)
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
let chromium;
try { ({ chromium } = require("playwright")); } catch { console.log("playwright 없음: 건너뜀"); process.exit(0); }

const URL_ = process.env.ACP_QA_URL || "http://127.0.0.1:8795/";
const STATE = process.env.ACP_QA_STATE;
const SHOTS = process.env.ACP_QA_SHOTS || path.join(STATE || ".", "shots");
const token = JSON.parse(fs.readFileSync(path.join(STATE, "access.json"), "utf8")).token;
const workspace = path.join(STATE, "workspace");
fs.mkdirSync(SHOTS, { recursive: true });

const problems = [];
let current = null;  // 실패하면 이 화면을 failure.png로 남긴다
async function page(browser, viewport, label) {
  const context = await browser.newContext({ viewport, serviceWorkers: "block", hasTouch: viewport.width < 500, isMobile: viewport.width < 500 });
  const p = await context.newPage();
  p.setDefaultTimeout(10000);
  p.on("pageerror", (error) => problems.push(`[${label}] pageerror ${error.message}`));
  // 기존 대화 읽기가 ACP 세션을 원본처럼 읽으려다 거절당하면(목록에서 다시 선택…) 실패로 본다.
  p.on("response", (response) => {
    const url = new URL(response.url());
    // 픽스처의 ACP 아닌 원본 행(019aaaaa-…-0009)은 기록 파일이 없어 원래 거절된다: 그 행만 빼고 본다.
    const asks = `${url.search} ${response.request().postData() || ""}`;
    if (response.status() >= 400 && /^\/api\/(chat\/|events|history\/)/.test(url.pathname) && !asks.includes("019aaaaa-0000-7000-8000-000000000009"))
      problems.push(`[${label}] ${response.status()} ${url.pathname}`);
  });
  p.on("console", (message) => {
    if (message.type() === "error" && !/Failed to load resource|ERR_ABORTED|net::/.test(message.text())) problems.push(`[${label}] console ${message.text()}`);
  });
  await p.goto(URL_);
  await p.fill("#login-token", token);
  await p.click("#login-submit");
  await p.waitForSelector(".card");
  current = p;
  return p;
}
const shot = async (p, name) => { await p.waitForTimeout(700); await p.screenshot({ path: path.join(SHOTS, `${name}.png`) }); };  // 시트·밀어 넣기 전환이 끝난 뒤
const card = (p, title) => p.locator(".card", { hasText: title }).first();

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    // ── 데스크톱 ──
    const d = await page(browser, { width: 1280, height: 860 }, "desktop");
    await card(d, "ACP 채팅 화면 점검").click();
    await d.waitForSelector(".acp-chat .msg.assistant .bubble p");
    assert.equal(await d.locator(".acp-chat-title").innerText(), "ACP 채팅 화면 점검 · 지난 대화");
    assert.ok(await d.locator(".acp-chat-thought:not([open])").count(), "생각은 접혀 있다");
    assert.equal(await d.locator(".acp-chat-tool[data-status=failed] .acp-chat-tool-state").innerText(), "실패");
    await shot(d, "desktop-history");
    // Enter 보내기 · Shift+Enter 줄바꿈
    await d.click("#acp-chat-input");
    await d.keyboard.type("첫 줄");
    await d.keyboard.press("Shift+Enter");
    await d.keyboard.type("느리게 둘째 줄");
    assert.equal(await d.inputValue("#acp-chat-input"), "첫 줄\n느리게 둘째 줄");
    await d.keyboard.press("Enter");
    await d.waitForFunction(() => document.querySelectorAll(".acp-chat .msg.assistant").length >= 2 &&
      document.querySelectorAll(".acp-chat .msg.assistant")[1].innerText.length > 20);
    assert.equal(await d.inputValue("#acp-chat-input"), "", "보낸 글은 비운다");
    assert.ok(await d.locator(".acp-chat-stop:not([hidden])").count(), "작업 중에는 중지가 보인다");
    assert.ok(await d.locator(".acp-chat-send[disabled]").count(), "작업 중에는 보내기가 꺼진다");
    await shot(d, "desktop-streaming");
    await d.click(".acp-chat-stop");
    await d.waitForSelector(".acp-chat-notice >> text=사용자가 중지했습니다.");
    assert.ok(await d.locator(".acp-chat-stop[hidden]").count());

    // 권한 모드·모델 바꾸기
    await d.selectOption(".acp-chat-tools .acp-chat-field:nth-child(2) select", "sonnet");
    await d.waitForFunction(() => document.querySelector(".acp-chat-tools .acp-chat-field:nth-child(2) select").value === "sonnet");

    // 질문 카드(단일+직접 입력, 복수, 단일)
    await card(d, "배포 질문").click();
    await d.waitForSelector(".acp-chat-request[data-status=open] .agent-block");
    assert.equal(await d.locator(".acp-chat-request .ab-type-choice").count(), 3);
    await shot(d, "desktop-question");
    const blocks = d.locator(".acp-chat-request .ab-type-choice");
    await blocks.nth(0).locator(".ab-choice-text").fill("하늘색");
    await blocks.nth(0).locator(".ab-primary").click();
    await d.waitForFunction(() => document.querySelectorAll(".acp-chat-request .ab-type-choice")[0].innerText.includes("직접 입력: 하늘색"));
    await blocks.nth(1).locator(".ab-option", { hasText: "단위 테스트" }).click();
    await blocks.nth(1).locator(".ab-option", { hasText: "되돌리기 절차" }).click();
    await blocks.nth(1).locator(".ab-primary").click();
    // 새로고침해도 열린 질문 카드가 남는다
    await d.reload();
    await d.fill("#login-token", token).catch(() => {});
    if (await d.locator("#login-submit:visible").count()) await d.click("#login-submit");
    await d.waitForSelector(".acp-chat-request[data-status=open] .ab-type-choice");
    assert.ok((await d.locator(".acp-chat-request").innerText()).includes("단위 테스트, 되돌리기 절차"), "답한 질문은 답한 채로 다시 보인다");
    await d.locator(".acp-chat-request .ab-type-choice").nth(2).locator(".ab-option", { hasText: "밤 11시" }).click();
    await d.locator(".acp-chat-request .ab-type-choice").nth(2).locator(".ab-primary").click();
    await d.waitForSelector(".acp-chat-request[data-status=answered]");
    await d.waitForSelector(".acp-chat .msg.assistant >> text=답을 받았습니다");

    // 승인 카드
    await card(d, "명령 실행 승인").click();
    await d.waitForSelector(".acp-chat-request[data-kind=permission] .ab-type-approval");
    await shot(d, "desktop-approval");
    await d.locator(".acp-chat-request .ab-btn", { hasText: "허용" }).first().click();
    await d.waitForSelector(".acp-chat-request[data-status=answered]");

    // 끊긴 실시간 연결은 /state를 다시 읽고 이어 붙인다
    await card(d, "ACP 채팅 화면 점검").click();
    await d.waitForSelector(".acp-chat-send");
    await d.fill("#acp-chat-input", "끊기 시험");
    await d.click(".acp-chat-send");
    await d.waitForFunction(() => [...document.querySelectorAll(".acp-chat .msg.assistant")].filter((n) => n.innerText.includes("다음으로 무엇을 할까요?")).length === 2 &&
      document.querySelector(".acp-chat-meta .badge")?.innerText === "대기", null, { timeout: 30000 });
    const texts = await d.locator(".acp-chat .msg.assistant").allInnerTexts();
    const last = texts[texts.length - 1];
    assert.equal(last.split("확인했습니다").length, 2, "끊긴 뒤 다시 이어도 글자가 두 번 붙지 않는다");
    assert.equal(last.split("다음으로 무엇을 할까요?").length, 2);

    // 터미널로 넘겨받기 → 기존 터미널 화면 → 돌아와서 '채팅으로 돌아오기'
    await d.click(".acp-chat-handoff");
    await d.waitForSelector("#terminal-screen:not([hidden]) .xterm", { timeout: 15000 });
    await d.waitForTimeout(800);
    await shot(d, "desktop-terminal");
    await d.click("#terminal-back").catch(() => {});
    await d.waitForSelector(".acp-chat-strip", { timeout: 15000 });
    await d.waitForTimeout(3500);  // 기존 대화 재확인(3초 주기)이 한 번 돈 뒤에도 오류 문구가 없어야 한다
    assert.equal(await d.locator("#detail >> text=목록에서 작업을 다시 선택").count(), 0, "터미널 상태 화면에 오류 문구 없음");
    await shot(d, "desktop-terminal-strip");
    d.once("dialog", (dialog) => dialog.accept());
    await d.click(".acp-chat-strip .primary");
    await d.waitForSelector(".acp-chat .acp-chat-notice >> text=채팅으로 돌아왔습니다.", { timeout: 15000 });

    // 새 세션 대화상자의 ACP 구역 → 만든 세션을 바로 연다
    await d.click("#new-session");
    await d.waitForSelector(".acp-chat-new");
    await d.check("input[name=acp-chat-agent][value=codex]", { force: true });
    await d.fill("#acp-chat-cwd", workspace);
    await d.waitForFunction(() => !document.querySelector(".acp-chat-start").disabled);
    await d.locator(".acp-chat-new").scrollIntoViewIfNeeded();
    await shot(d, "desktop-new-session");
    await d.click(".acp-chat-start");
    await d.waitForSelector(".acp-chat-title >> text=새 ACP 채팅");
    await d.waitForFunction(() => document.querySelector(".acp-chat-meta .badge")?.innerText === "대기");
    // 목록 밖 단축키·다른 세션 선택 후 복귀에도 오류가 없다
    await d.click(".acp-chat-messages");
    for (const key of ["ArrowUp", "ArrowDown", "i", "Enter", "Escape"]) await d.keyboard.press(key);
    await card(d, "기존 터미널 세션").click();
    await d.waitForSelector("#messages");
    await card(d, "ACP 채팅 화면 점검").click();
    await d.waitForSelector(".acp-chat-messages");

    // ── 휴대폰 360px ──
    const m = await page(browser, { width: 360, height: 780 }, "phone");
    await card(m, "배포 질문").click();
    await m.waitForSelector(".acp-chat-request");
    await m.waitForTimeout(400);
    await shot(m, "phone-question-answered");
    await m.goBack().catch(() => {});
    await card(m, "명령 실행 승인").click();
    await m.waitForSelector(".acp-chat");
    await m.waitForTimeout(400);
    await shot(m, "phone-approval-answered");
    await m.goBack().catch(() => {});
    await card(m, "쉬는 세션").click();
    await m.waitForFunction(() => document.querySelector(".acp-chat-meta .badge")?.innerText === "대기", null, { timeout: 15000 });
    await m.fill("#acp-chat-input", "질문 다시 해 줘");
    await m.click(".acp-chat-send");
    await m.waitForSelector(".acp-chat-request[data-status=open] .ab-type-choice", { timeout: 15000 });
    await m.locator(".acp-chat-request").scrollIntoViewIfNeeded();
    await shot(m, "phone-question-open");
    const width = await m.evaluate(() => document.documentElement.scrollWidth);
    assert.ok(width <= 360, `가로 넘침 없음 (${width})`);
    await m.fill("#acp-chat-input", "글을 쓰는 중");
    await shot(m, "phone-composer");
    await m.goBack().catch(() => {});
    // 휴대폰 스트리밍·열린 승인 카드(데스크톱에서 만든 새 세션)
    await card(m, "새 ACP 채팅").click();
    await m.waitForFunction(() => document.querySelector(".acp-chat-meta .badge")?.innerText === "대기", null, { timeout: 15000 });
    await m.fill("#acp-chat-input", "느리게 보여 줘");
    await m.click(".acp-chat-send");
    await m.waitForFunction(() => [...document.querySelectorAll(".acp-chat .msg.assistant")].some((n) => n.innerText.length > 30), null, { timeout: 15000 });
    await shot(m, "phone-streaming");
    await m.waitForFunction(() => document.querySelector(".acp-chat-meta .badge")?.innerText === "대기", null, { timeout: 30000 });
    await m.fill("#acp-chat-input", "승인 받아 줘");
    await m.click(".acp-chat-send");
    await m.waitForSelector(".acp-chat-request[data-status=open] .ab-btn", { timeout: 15000 });
    await shot(m, "phone-approval-open");
    assert.ok(await m.evaluate(() => document.documentElement.scrollWidth) <= 360, "승인 카드 가로 넘침 없음");
    await m.goBack().catch(() => {});
    await m.waitForSelector("#new-session:visible, #empty-pane-new:visible").catch(() => {});
    await m.click("#new-session").catch(() => m.click("#empty-pane-new"));
    await m.waitForSelector(".acp-chat-new");
    await m.locator(".acp-chat-new").scrollIntoViewIfNeeded();
    await shot(m, "phone-new-session");
    await m.keyboard.press("Escape");
    // 터미널 상태 화면(휴대폰)
    await card(m, "ACP 채팅 화면 점검").click();
    await m.waitForSelector(".acp-chat-handoff");
    await m.click(".acp-chat-handoff");
    await m.waitForSelector("#terminal-screen:not([hidden]) .xterm", { timeout: 15000 });
    await m.waitForTimeout(800);
    await shot(m, "phone-terminal");
    await m.goBack().catch(() => {});
    if (await card(m, "ACP 채팅 화면 점검").isVisible()) await card(m, "ACP 채팅 화면 점검").click();
    await m.waitForSelector(".acp-chat-strip", { timeout: 15000 });
    await m.waitForTimeout(3500);
    assert.equal(await m.locator("#detail >> text=목록에서 작업을 다시 선택").count(), 0, "휴대폰 터미널 상태 화면에 오류 문구 없음");
    await shot(m, "phone-terminal-strip");
    m.once("dialog", (dialog) => dialog.accept());
    await m.click(".acp-chat-strip .primary");
    await m.waitForSelector(".acp-chat-messages", { timeout: 15000 });
  } catch (error) {
    await current?.screenshot({ path: path.join(SHOTS, "failure.png") }).catch(() => {});
    throw error;
  } finally {
    await browser.close();
  }
  if (problems.length) { console.error(problems.join("\n")); process.exit(1); }
  console.log("ACP 채팅 화면 점검 통과 ·", SHOTS);
})().catch(async (error) => { console.error(error); await current?.screenshot({ path: path.join(SHOTS, "failure.png") }).catch(() => {}); console.error(problems.join("\n")); process.exit(1); });
