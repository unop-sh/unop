// Drive a headless Chrome through its DevTools protocol. It needs Node 22 or later and Chrome, and no npm package.
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

/** Open a page. problems gets each console error, exception, failed file, and CSP violation. */
export async function browser(chrome) {
  const profile = mkdtempSync(join(tmpdir(), "unop-chrome-"));
  const child = spawn(chrome, ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "--no-first-run", "--disable-gpu",
    "--disable-background-networking", "--disable-component-update", "--disable-sync",
    "--use-mock-keychain", "--password-store=basic",  // never the keychain of the person: macOS shows a question for it
    "--window-size=1280,900", "about:blank"], { stdio: ["ignore", "ignore", "pipe"] });
  process.on("exit", () => child.kill("SIGKILL"));  // a test that stops leaves no browser
  for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => process.exit(1));
  const address = await new Promise((resolve, reject) => {
    let text = "";
    child.stderr.on("data", data => { text += data; const found = text.match(/ws:\/\/\S+/); if (found) resolve(found[0]); });
    child.on("exit", () => reject(new Error(`Chrome stopped: ${text}`)));
  });
  const targets = await (await fetch(`http://${new URL(address).host}/json`)).json();
  const socket = new WebSocket(targets.find(item => item.type === "page").webSocketDebuggerUrl);
  await new Promise(resolve => socket.addEventListener("open", resolve));
  const open = new Map(), problems = [], requests = [];
  let next = 0;
  socket.addEventListener("message", ({ data }) => {
    const message = JSON.parse(data), { method, params } = message;
    if (message.id) {
      open.get(message.id)(message);
      open.delete(message.id);
    } else if (method === "Runtime.exceptionThrown") problems.push(params.exceptionDetails.exception?.description ?? params.exceptionDetails.text);
    else if (method === "Runtime.consoleAPICalled" && ["error", "warning"].includes(params.type)) problems.push(params.args.map(item => item.value ?? item.description).join(" "));
    else if (method === "Log.entryAdded" && ["error", "warning"].includes(params.entry.level)) problems.push(`${params.entry.text} ${params.entry.url ?? ""}`);
    else if (method === "Network.requestWillBeSent") requests.push(params.request.url);
  });
  // Chrome can close the connection before it answers Browser.close. Without this, that request stays open and Node stops with exit code 13.
  socket.addEventListener("close", () => { for (const answer of open.values()) answer({ error: { message: "Chrome closed the connection" } }); open.clear(); });
  const send = async (method, params = {}) => {
    const id = ++next, answer = new Promise(resolve => open.set(id, resolve));
    socket.send(JSON.stringify({ id, method, params }));
    const { result, error } = await answer;
    if (error) throw new Error(`${method}: ${error.message}`);
    return result;
  };
  for (const name of ["Page", "Runtime", "Log", "Network"]) await send(`${name}.enable`);
  const page = {
    problems, requests, send,
    async run(expression) {
      const { result, exceptionDetails } = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true, userGesture: true });
      if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
      return result.value;
    },
    async until(expression, what = expression) {
      for (let count = 0; count < 200; count++) {
        const value = await page.run(expression).catch(() => null);  // the page can change at this moment
        if (value) return value;
        await wait(50);
      }
      throw new Error(`timeout: ${what}\n${problems.join("\n")}\n${await page.run("document.body.innerText")}`);
    },
    async go(url) { await send("Page.navigate", { url }); await page.until("document.readyState === 'complete'"); },
    async key(key, modifiers = 0) {
      const code = { Enter: 13, Escape: 27, Tab: 9, ArrowDown: 40, ArrowUp: 38, ArrowRight: 39, ArrowLeft: 37 }[key] ?? key.toUpperCase().charCodeAt(0);
      const event = { key, modifiers, windowsVirtualKeyCode: code, code: key.length === 1 ? `Key${key.toUpperCase()}` : key };
      await send("Input.dispatchKeyEvent", { type: "keyDown", ...event, ...(key === "Enter" ? { text: "\r" } : {}) });
      await send("Input.dispatchKeyEvent", { type: "keyUp", ...event });
    },
    async type(text) {
      await page.until("document.activeElement.matches('input, textarea, [contenteditable]')", "a text field with the focus");  // Chrome applies autofocus after the load
      await send("Input.insertText", { text });
    },
    click: selector => page.run(`(() => { const node = document.querySelector(${JSON.stringify(selector)}); node.focus(); node.click(); })()`),
    size: (width, height) => send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false }),
    prefer: (name, value) => send("Emulation.setEmulatedMedia", { features: [{ name, value }] }),
    /** Save a picture if UNOP_SHOTS names a directory. */
    async shot(name) {
      if (!process.env.UNOP_SHOTS) return;
      await wait(250);  // the motion of a drawer
      writeFileSync(join(process.env.UNOP_SHOTS, `${name}.png`), Buffer.from((await send("Page.captureScreenshot")).data, "base64"));
    },
    async close() {
      const ended = new Promise(resolve => child.on("exit", resolve));
      await send("Browser.close").catch(() => {});
      await Promise.race([ended, wait(3000).then(() => child.kill("SIGKILL"))]);
      rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    },
  };
  return page;
}

export function check(value, what) {
  if (!value) throw new Error(`failed: ${what}`);
}

/** The scripts and styles that Chrome received, in bytes of the network. All are from this server. */
export async function payload(page, name) {
  const files = await page.run(`performance.getEntriesByType("resource").filter(item => /\\.(m?js|css)$/.test(new URL(item.name).pathname)).map(item => [item.name, item.encodedBodySize, item.decodedBodySize])`);
  const sum = place => files.reduce((all, item) => all + item[place], 0);
  console.log(`${name}: ${files.length} scripts and styles, ${sum(1)} bytes on the network, ${sum(2)} bytes in the page`);
  check(files.some(([url]) => url.endsWith("/panel.js")) && sum(1) > 0 && sum(1) < 150_000, `${name}: less than 150 KB`);
  check(page.requests.every(url => /^(data|blob|about|chrome)/.test(url) || new URL(url).origin === new URL(files[0][0]).origin), `${name}: no request to a different server`);
}

/** Text with too little contrast (WCAG AA: 4.5, or 3 for large text). Text that is not active, or behind something, does not count. */
const CONTRAST = `(() => {
  const pen = Object.assign(document.createElement("canvas"), { width: 1, height: 1 }).getContext("2d", { willReadFrequently: true });
  const rgba = color => { pen.clearRect(0, 0, 1, 1); pen.fillStyle = color; pen.fillRect(0, 0, 1, 1); const [r, g, b, a] = pen.getImageData(0, 0, 1, 1).data; return [r, g, b, a / 255]; };
  const over = (top, back) => [0, 1, 2].map(i => top[i] * top[3] + back[i] * (1 - top[3]));
  const light = color => color.map(c => (c /= 255) <= .03928 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4).reduce((sum, c, i) => sum + c * [.2126, .7152, .0722][i], 0);
  const found = [];
  for (const item of document.querySelectorAll("body *")) {
    if (![...item.childNodes].some(node => node.nodeType === 3 && node.data.trim()) || !item.checkVisibility({ visibilityProperty: true, opacityProperty: true }) || item.closest(":disabled, [inert], option, script, .skip")) continue;
    const chain = []; let dim = false;
    for (let node = item; node; node = node.parentElement) { const style = getComputedStyle(node); chain.push(rgba(style.backgroundColor)); dim ||= Number(style.opacity) < 1; }
    if (dim) continue;
    const back = chain.reverse().reduce((under, color) => over(color, under), [255, 255, 255]), style = getComputedStyle(item), size = parseFloat(style.fontSize);
    if (!size) continue;
    const [a, b] = [light(over(rgba(style.color), back)), light(back)].sort((x, y) => y - x), ratio = (a + .05) / (b + .05), least = size >= 24 || size >= 18.66 && style.fontWeight >= 700 ? 3 : 4.5;
    if (ratio < least) found.push(item.className + " " + item.textContent.trim().slice(0, 30) + ": " + ratio.toFixed(2));
  }
  return [...new Set(found)];
})()`;
/** The page in dark and light, wide and on a phone: no scroll to the side, enough contrast, and four pictures. */
export async function looks(page, name) {
  const theme = off => page.run(`document.querySelector('link[href="/theme.css"]').disabled = ${off}`);  // the colors of a test theme are not those of unop
  await theme(true);
  const saved = await page.run(`document.documentElement.dataset.theme ?? ""`);  // a choice of the user wins over the system
  await page.run(`delete document.documentElement.dataset.theme`);
  for (const [scheme, width, height] of [["dark", 1440, 900], ["light", 1440, 900], ["dark", 390, 844], ["light", 390, 844]]) {
    await page.prefer("prefers-color-scheme", scheme);
    await page.size(width, height);
    await wait(400);  // the motion and the lines of the graph
    check(await page.run("document.documentElement.scrollWidth <= innerWidth"), `${name} ${scheme} ${width}: no scroll to the side`);
    const weak = await page.run(CONTRAST);
    check(!weak.length, `${name} ${scheme} ${width}: contrast of ${weak.join(" | ")}`);
    await page.shot(`${name}-${width > 400 ? "desktop" : "mobile"}-${scheme}`);
  }
  if (saved) await page.run(`document.documentElement.dataset.theme = "${saved}"`);
  await theme(false);
  await page.size(1440, 900);
  await page.prefer("prefers-color-scheme", "dark");
}

/** Run one test function with a page. Exit code 1 and one message for a failure. */
export async function test(work) {
  const chrome = [process.env.UNOP_CHROME, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/usr/bin/google-chrome", "/usr/bin/chromium",
    "/usr/bin/chromium-browser"].find(path => path && existsSync(path));
  if (!chrome || typeof WebSocket === "undefined") {
    console.error("This test needs Node 22 or later, and Chrome. UNOP_CHROME can name the program.");
    process.exit(77);
  }
  const page = await browser(chrome);
  try {
    await work(page);
    check(!page.problems.length, `the console is empty:\n${page.problems.join("\n")}`);
    const own = [process.env.UNOP_URL, "data:", "about:"].filter(Boolean);
    check(page.requests.every(url => own.some(start => url.startsWith(start))), `no other server: ${page.requests.join(" ")}`);
    console.log("ok");
  } catch (error) {
    console.error(error.stack, "\n", page.problems.join("\n"));
    process.exitCode = 1;
  } finally {
    await page.close();
  }
}
