// Plugins & Guardrails of a real server. test_guard_page.py starts it for unop-daemon and for unop-studio.
import { check, looks, test } from "../../../unop-ui/tests/browser.mjs";

const url = process.env.UNOP_URL, name = process.env.SHOT;
const text = selector => `document.querySelector(${JSON.stringify(selector)}).innerText`;
const key = value => `[data-key='${value}']`;
/** The server runs unop check for each change. That can take long on a busy computer. */
const settled = async (page, expression) => { for (let count = 0; ; count++) try { return await page.until(expression); } catch (error) { if (count === 5) throw error; } };
/** The page ignores a press while the server checks the last change. */
const idle = page => settled(page, "!document.querySelector('#guard-list').hasAttribute('aria-busy')");
const state = value => `document.querySelector(${JSON.stringify(key(value))})?.getAttribute("aria-checked")`;

async function enter(page, token) {
  await page.send("Network.clearBrowserCookies");
  await page.go(`${url}/login`);
  await page.type(token);
  await page.key("Enter");
  await page.until("location.pathname === '/' && document.querySelector('#tab-plugins')");
  await page.click("#tab-plugins");
  await page.until("document.querySelectorAll('.plugin').length > 40");
}

await test(async page => {
  await page.size(1440, 900);
  await enter(page, process.env.ADMIN_TOKEN);
  const all = await page.run(text("#plugins"));
  for (const word of ["Connections", "Locked by operator", "Locked by workspace.toml", "used here", "Overridden", "my_mail:CustomMail", "proxy.example.com:3128", "ship-hook", "env://HOOK_NAME", "Necessary", "Each run"]) check(all.includes(word), `${word} in ${all}`);
  check(!/s3cret|PROXY_LOGIN/.test(await page.run("document.documentElement.outerHTML")), "no secret in the page");
  check(!await page.run("[...document.querySelectorAll('#plugins :is(button, input, select)')].find(item => !(item.getAttribute('aria-label') || item.innerText.trim() || item.labels?.length))?.outerHTML"), "each control has a name");
  await looks(page, `${name}-plugins`);

  // A lock keeps its focus and its reason, and a press changes nothing.
  const locked = "switch connection:redis workspace";
  await page.run(`document.querySelector(${JSON.stringify(key(locked))}).focus()`);
  await page.key("Enter");
  await page.until(`${text(".toasts")}.includes("Locked by workspace.toml")`);
  check(await page.run(state(locked)) === "false" && await page.run(`document.activeElement.dataset.key`) === locked && await page.run("document.activeElement.title.includes('Locked')"), "the lock");

  // The keyboard switches a plugin off and on, and the focus stays.
  for (const scope of ["workspace", "workflow"]) {
    const one = `switch connection:postgres ${scope}`;
    await page.run(`document.querySelector(${JSON.stringify(key(one))}).focus()`);
    for (const wanted of ["false", "true"]) {
      await page.key("Enter");
      await settled(page, `${state(one)} === "${wanted}" && !document.querySelector("#guard-list").hasAttribute("aria-busy")`);
      check(await page.run("document.activeElement.dataset.key") === one, "the focus stays");
      check((await page.run(text("#plugins"))).includes(`Off in ${scope === "workspace" ? "config.toml" : "workflow.py"}`) === (wanted === "false"), "the badge");
    }
  }
  // A plugin that the workflow uses: the page says that no run starts.
  await page.click(key("switch connection:ssh workspace"));
  await settled(page, `${text(".toasts")}.includes("cannot run now")`);
  await idle(page);
  await page.shot(`${name}-plugins-off`);
  await page.click(key("switch connection:ssh workspace"));
  await settled(page, `${state("switch connection:ssh workspace")} === "true"`);
  await idle(page);

  // Packs.
  await page.click(key("attach"));
  await settled(page, `document.querySelector(${JSON.stringify(key("detach workspace ../packs/shared.toml"))})`);
  await idle(page);
  await page.click(key("detach workspace ../packs/shared.toml"));
  await settled(page, `document.querySelector(${JSON.stringify(key("attach"))})`);

  // The filter.
  await page.run("document.querySelector('#plugins input[type=search]').focus()");
  await page.type("runner acp");
  await page.until("document.querySelectorAll('.plugin').length === 1");
  check((await page.run(text(".plugin"))).includes("Locked by operator"), "the filter");

  // A viewer sees the same state, and no switch.
  await enter(page, process.env.VIEWER_TOKEN);
  check(!await page.run("document.querySelector('#plugins :is([role=switch], [data-key=attach])')") && (await page.run(text("#plugins"))).includes("config.toml: on"), "a viewer only looks");
  await page.shot(`${name}-plugins-viewer`);
  await page.size(390, 844);
  check(await page.run("document.documentElement.scrollWidth <= innerWidth"), "a viewer on a phone");
  await page.shot(`${name}-plugins-viewer-mobile`);
});
