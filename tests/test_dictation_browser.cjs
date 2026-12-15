"use strict";

// Optional Playwright smoke test. Intercept every request, including the document.
// No running server, personal profile, recording file or hardware microphone.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
let chromium;
try { ({ chromium } = require("playwright")); } catch {}

test("Nano fake microphone, retry, reload, explicit send and delete", { skip: !chromium, timeout: 45000 }, async t => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"] });
  t.after(() => browser.close());
  const page = await browser.newPage({ serviceWorkers: "block" });
  page.setDefaultTimeout(7000);
  const html = fs.readFileSync(path.join(__dirname, "../web/index.html"), "utf8")
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>|<link\b[^>]*>/gi, "");
  const chunks = [];
  let failure = 503;
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: html });
    if (url.pathname === "/api/preferences") return route.fulfill({ json: { air15Dictation: true } });
    if (url.pathname !== "/api/dictation/chunk") return route.abort();
    const { id, pcm } = route.request().postDataJSON();
    assert.match(id, /^[a-f0-9-]{36}$/);
    assert.ok(/^[a-zA-Z0-9+/]+={0,2}$/.test(pcm));
    const size = Buffer.from(pcm, "base64").length;
    assert.ok(size > 0 && size <= 12 * 32000 && size % 2 === 0);
    chunks.push({ id, size });
    const status = failure || 200;
    if (failure === 503) failure = 0;
    return route.fulfill({ status, json: status === 200 ? { id, text: "test" } : {} });
  });
  async function open() {
    await page.goto("https://dictation.invalid/");
    await page.addScriptTag({ path: path.join(__dirname, "../web/app.js") });
    await page.evaluate(async () => {
      // Count only durable requests here. Live previews have separate failure/late-response tests.
      NanoDictation.prototype.showPreview = async () => {};
      navigator.mediaDevices.getUserMedia = async () => {
        const audio = new AudioContext();
        const tone = audio.createOscillator();
        const output = audio.createMediaStreamDestination();
        tone.connect(output);
        tone.start();
        await audio.resume();
        return output.stream;
      };
      state.authenticated = state.terminalVisible = true;
      state.terminal = { id: "fake" };
      await loadQuickReplyPreferences();
      bindDraftInput($("terminal-draft"));
      window.sends = 0;
      $("draft-paste").disabled = false;
      $("draft-paste").onclick = () => window.sends++;
      $("terminal-draft").value = "base";
      $("draft-mic").onclick = toggleDraftDictation;
      $("draft-mic").click();
    });
  }
  const waitRecording = () => page.waitForFunction(() => state.dictation?.record.tail);
  const waitDone = () => page.waitForFunction(() => !state.dictation);
  const click = id => page.evaluate(id => $(id).click(), id);
  const errors = [];
  page.on("pageerror", error => errors.push(error.name));
  await open();
  await waitRecording();
  await click("dictation-overlay-send");
  await click("dictation-overlay-send");
  await waitDone();
  assert.equal(await page.evaluate(() => sends === 1 && $("terminal-draft").value === "base test"), true);
  assert.equal(chunks.length, 2);
  assert.deepEqual(chunks[0], chunks[1]);

  failure = 403;
  await click("draft-mic");
  await waitRecording();
  await click("dictation-overlay-send");
  await page.waitForFunction(() => state.dictation?.problem);
  assert.equal(await page.evaluate(() => sends), 1);
  failure = 0;
  await open();
  await page.waitForFunction(() => state.dictation?.problem);
  await page.evaluate(() => { $("terminal-draft").value = ""; });
  await click("dictation-retry");
  await waitDone();
  assert.deepEqual(chunks[2], chunks[3]);
  assert.equal(await page.evaluate(() => !sends && $("terminal-draft").value === "base test test"), true);

  failure = 403;
  await click("draft-mic");
  await waitRecording();
  await click("dictation-overlay-stop");
  await page.waitForFunction(() => state.dictation?.problem);
  page.once("dialog", dialog => dialog.accept());
  await click("dictation-delete");
  await waitDone();
  assert.equal(await page.evaluate(async () => {
    const db = await nanoDatabase();
    const count = await nanoTransaction(db, store => store.count());
    db.close();
    return count;
  }), 0);
  assert.deepEqual(errors, []);
});
