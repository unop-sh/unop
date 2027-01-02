// Self-hosted libraries in a real browser. test_vendor.py starts the server. The test also fails for a CSP violation or a request to a different server.
import { check, test } from "./browser.mjs";

const url = process.env.UNOP_URL;

await test(async page => {
  await page.go(`${url}/login`);
  check(!page.requests.some(item => item.includes("/ui/vendor/")), "the sign-in page loads no library");
  await page.type(process.env.UNOP_TOKEN);
  await page.key("Enter");
  await page.until(`document.querySelector("#tab-panel-show")`);
  await page.until("window.motion && window.more === 3");
  await page.click("#tab-panel-show");
  await page.until(`document.querySelector("#box")?.innerText === "size 3"`);
  const style = await page.run(`(() => { const found = getComputedStyle(document.querySelector("#box")); return found.marginTop + " " + found.transform; })()`);
  check(style === "28px matrix(1, 0, 0, 1, 5, 0)", style);
});
