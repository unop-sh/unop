// The daemon page in a real browser, with the stub of the API. test_ui.py starts it.
import { check, looks, test } from "../../../unop-ui/tests/browser.mjs";

const url = process.env.UNOP_URL, CTRL = 2;
const text = selector => `document.querySelector(${JSON.stringify(selector)}).innerText`;
const press = (scope, label) => `[...document.querySelectorAll(${JSON.stringify(scope + " button")})].find(item => item.innerText.startsWith(${JSON.stringify(label)}) && item.checkVisibility({ visibilityProperty: true })).click()`;

await test(async page => {
  await page.size(1280, 900);
  await page.go(`${url}/login`);
  await page.until(`document.querySelector("#sso a[href='/login/start']")?.checkVisibility()`);
  await page.shot("daemon-login");
  await page.type("wrong");
  await page.key("Enter");
  await page.until(`${text("#message")}.includes("Sign-in failed")`);
  check(page.problems.length === 1 && page.problems.pop().includes("401"), "only the wrong token gives an error");
  await page.type("test");
  await page.key("Enter");
  await page.until("location.pathname === '/' && document.querySelectorAll('.runs li').length === 4");
  await page.until(`${text("#link")}.includes("Live")`);
  await page.shot("daemon-overview");
  await looks(page, "daemon");
  await page.size(1280, 900);

  // Hostile text stays text. The request, the target, and the undo action come before the decision.
  check(!await page.run("window.pwned") && !await page.run("document.querySelector('main img')"), "no markup from the API");
  const card = await page.run(text("#needs article"));
  check(card.includes("\\u202e") && card.indexOf("POST https://") < card.indexOf("close_ticket") && card.indexOf("close_ticket") < card.indexOf("Approve"), card);
  check((await page.run(text("#needs article:nth-of-type(2)"))).includes("Cannot be undone"), "an action without undo");
  for (const word of ["2 approvals from different persons", "1 of 2 distinct principals approved: alice", "alice approved with terminal", "terminal (person 2)", "Send data to the web service"]) check(card.includes(word), `${word} in ${card}`);

  // Drawer: it keeps the list, shows the timeline, and Escape gives the focus back.
  await page.click("[data-key='run  r-done']");
  await page.until(`${text("#drawer")}.includes("LIVE")`);
  check(await page.run("document.activeElement.id") === "drawer-title", "the drawer takes the focus");
  const drawer = await page.run(text("#drawer"));
  for (const word of ["APPROVED", "ALLOWED", "CACHED", "BLOCKED", "1.5 s", "1,200 tokens", "Replay", "Rollback"]) check(drawer.includes(word), `${word} in ${drawer}`);
  check(await page.run("document.querySelectorAll('.runs li').length") === 4 && await page.run("location.hash") === "#run/r-done", "the list stays");
  await page.run("for (const item of document.querySelectorAll('#drawer details')) item.open = true");
  await page.until(`${text("#drawer")}.includes("run.SUCCEEDED")`);
  check((await page.run(text("#drawer"))).includes("unop logs r-done -f --jsonl"), "the commands for a terminal");
  await page.shot("daemon-drawer");
  await page.key("Escape");
  check(await page.run("document.querySelector('#drawer').inert && document.activeElement.dataset.key") === "run  r-done", "Escape closes and gives the focus back");

  // Palette.
  await page.key("k", CTRL);
  await page.until("document.querySelector('.palette').open");
  await page.type("approve delete");
  await page.shot("daemon-palette");
  await page.key("Enter");
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  check((await page.run(text("dialog[open]"))).includes("DELETE https://") && await page.run("document.activeElement.innerText") === "Cancel", "the question shows the request, and Cancel has the focus");
  await page.key("Tab");
  await page.key("Enter");
  await page.until(`${text(".toasts")}.includes("Approved")`);
  await page.until("document.querySelectorAll('#needs article').length === 2");
  await page.key("k", CTRL);
  await page.type("steer r-live");
  await page.key("Enter");
  await page.until("document.activeElement.id === 'steer-text'");
  await page.type("use the backup");
  await page.key("Enter");
  await page.until(`${text(".toasts")}.includes("Steered") && ${text("#drawer")}.includes("use the backup")`);
  await page.key("k", CTRL);
  await page.key("Escape");
  check(await page.run("!document.querySelector('.palette').open && !document.querySelector('#drawer').inert"), "Escape closes the palette only");
  await page.key("Escape");

  // Theme: it follows the system, then the choice of the person, also after a new load.
  const scheme = "getComputedStyle(document.documentElement).colorScheme", back = "getComputedStyle(document.body).backgroundColor";
  await page.prefer("prefers-color-scheme", "dark");
  const dark = await page.run(back);
  await page.click("#theme");
  check(await page.run(scheme) === "light" && await page.run(back) !== dark, "the button changes the theme");
  await page.go(`${url}/`);
  check(await page.run(scheme) === "light", "the choice stays");
  await page.until("document.querySelectorAll('.runs li').length === 4");
  await page.shot("daemon-light");
  check(await page.run("getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()") === "rgb(190, 160, 255)", "theme.css of ui_dir wins");

  // Workflow plan, run, and a version that nobody accepted.
  await page.run(press("#workflows", "Check plan"));
  await page.until(`${text("#drawer")}.includes("asks you first")`);
  check((await page.run(text("#drawer .summary"))).includes("It can change"), "the summary is in the plan");
  await page.shot("daemon-plan");
  await page.key("Escape");

  // A new workflow from a template. Its plan opens, and nothing runs.
  await page.run(press("#workflows", "New workflow"));
  await page.until(`${text("#drawer")}.includes("mail-intake")`);
  check((await page.run(text("#drawer"))).includes("change them in the file workflow.py of the folder, or in Studio under Settings"), "the form says where to change the example addresses");
  await page.run("document.querySelector('[data-key=\"template mail-intake\"]').click(); document.querySelector('#drawer [data-key=starter-name]').focus()");
  check(await page.run("(() => { const name = document.querySelector('#drawer [data-key=starter-name]'); name.value = 'Inbox Copy'; const wrong = name.validity.patternMismatch && name.title.includes('for example'); name.value = ''; return wrong; })()"), "a wrong name gets an example");
  await page.type("inbox-copy");
  await page.shot("daemon-new");
  await page.key("Enter");
  await page.until(`${text("#drawer-title")} === "Plan: inbox-copy"`);
  check(await page.run("fetch('/posts').then(reply => reply.json()).then(rows => JSON.stringify(rows.find(row => row[0] === '/api/workflows')[1]))") === '{"template":"mail-intake","name":"inbox-copy"}', "the choice goes to the server");
  check(!await page.run("window.pwned"), "no markup from a template");
  await page.key("Escape");
  await page.run("document.querySelector('[aria-label=\"Run new one\"]').click()");
  await page.until(`${text(".toasts")}.includes("not accepted yet")`);
  await page.run(press(".toasts", "Copy command"));
  await page.until(`${text(".toasts")}.includes("Cop")`);

  // Rollback asks first. Replay calls nothing.
  await page.click("[data-key='run  r-done']");
  await page.until(`${text("#drawer")}.includes("Rollback")`);
  await page.run(press("#drawer", "Replay"));
  await page.until(`${text(".toasts")}.includes("Replayed")`);
  await page.run(press("#drawer", "Rollback"));
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until(`${text(".toasts")}.includes("Rolled back") && ${text("#drawer")}.includes("Undone")`);

  // Tabs with the arrow keys, the live events with a filter, and the panel of a plugin.
  await page.key("Escape");
  await page.run("document.querySelector('#tab-runs').focus()");
  await page.key("ArrowRight");
  await page.until(`!document.querySelector('#activity').hidden && ${text("#events")}.includes("run.ROLLED_BACK")`);
  await page.run("document.querySelector('#events input').focus()");
  await page.type("no such event");
  await page.until(`${text("#events")}.includes("0 events")`);
  await page.shot("daemon-events");
  await page.run("document.querySelector('#tab-panel-demo').click()");
  await page.until(`${text("#panel-demo")}.includes("4 runs")`);
  check((await page.run(text("#panel-demo"))).includes("has no action kill-all"), "a panel cannot use an action that is not in its list");

  // The views of the sidebar. One section can show in two views.
  await page.click("#tab-workflows");
  check(await page.run("document.querySelector('#workflows').checkVisibility() && !document.querySelector('#runs').checkVisibility() && location.hash === '#view/workflows'"), "only the workflows");
  await page.click("#tab-connections");
  await page.until(`${text("#connections-list")}.includes("packs/desk.toml") && ${text("#connections-list")}.includes("env://TOKEN") && ${text("#connections-list")}.includes("<img src=x")`);
  await page.click("#tab-audit");
  await page.until(`${text("#decisions")}.includes("approved") && ${text("#decisions")}.includes("<img src=x")`);
  await page.click("#tab-metrics");
  await page.until(`${text("#numbers")}.includes('say "hi"') && ${text("#numbers")}.includes("75%") && ${text("#numbers")}.includes("up to 1.0 s") && ${text("#numbers")}.includes("2.0 s")`);
  check(!(await page.run(text("#numbers"))).includes("hidden") && !await page.run("window.pwned"), "the numbers of this workspace only");
  await looks(page, "daemon-metrics");
  await page.prefer("prefers-color-scheme", "light");
  await page.size(1280, 900);

  // j and k go through the rows. Enter opens a run. On an approval, Enter goes to the button and decides nothing.
  await page.click("#tab-runs");
  await page.run("document.activeElement.blur()");
  await page.key("j");
  await page.key("j");
  await page.key("k");
  await page.key("j");
  const row = await page.run("document.activeElement.dataset.key");
  check(row === await page.run("document.querySelectorAll('.runs button')[1].dataset.key"), row);
  await page.key("Enter");
  await page.until("!document.querySelector('#drawer').inert");
  await page.key("Escape");
  check(await page.run("document.activeElement.dataset.key") === row, "Escape gives the focus back to the row");
  await page.click("#tab-approvals");
  await page.run("document.activeElement.blur()");
  const open = await page.run("document.querySelectorAll('#needs article').length");
  await page.key("j");
  await page.key("Enter");
  check(await page.run("document.activeElement.innerText") === "Approve" && await page.run("document.querySelectorAll('#needs article').length") === open, "one Enter does not approve");
  await page.click("#tab-overview");

  // Stop everything.
  await page.click("#kill-all");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until("!document.querySelector('#halted').hidden && !document.querySelector('#rearm').hidden");
  await page.click("#rearm");
  await page.until("document.querySelector('#halted').hidden");

  // The switch opens the other workspace, and each read then has its address.
  page.requests.length = 0;
  await page.key("k", CTRL);
  await page.type("open workspace lab");
  await page.key("Enter");
  await page.until("location.search === '?workspace=lab' && document.querySelector('#workspace')?.value === 'lab' && document.querySelectorAll('.runs li').length > 3");
  const sent = page.requests.slice(page.requests.findIndex(item => item.includes("/?workspace=lab")));  // the old page can send one more read before it goes
  check(sent.some(item => item.includes("/api/workspaces/lab/runs")) && !sent.some(item => /\/api\/(runs|approvals|events|status)/.test(item)), page.requests.join(" "));
  await page.shot("daemon-workspace");

  // A narrow page has no sideways scroll. Motion stops if the person asks for that.
  await page.size(375, 812);
  await page.run("document.querySelector('#tab-overview').click()");
  await page.click("[data-key='run  r-wait']");
  await page.until(`${text("#drawer")}.includes("WAITING")`);
  await page.shot("daemon-mobile-drawer");
  await page.key("Escape");
  await page.shot("daemon-mobile");
  check(await page.run("document.documentElement.scrollWidth <= innerWidth"), "no sideways scroll");
  await page.prefer("prefers-reduced-motion", "reduce");
  check(await page.run("getComputedStyle(document.querySelector('.drawer')).transitionDuration") === "0s", "reduced motion");
});
