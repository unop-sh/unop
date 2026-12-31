// The hub page in a real browser, with a real hub and two real daemons. test_hub.py starts them.
import { check, test } from "../../unop-ui/tests/browser.mjs";

const url = process.env.UNOP_URL, CTRL = 2;
const text = selector => `document.querySelector(${JSON.stringify(selector)}).innerText`;
const press = (scope, label) => `[...document.querySelectorAll(${JSON.stringify(scope + " button")})].find(item => item.innerText.startsWith(${JSON.stringify(label)}) && item.checkVisibility({ visibilityProperty: true })).click()`;
const palette = async (page, words) => {
  await page.key("k", CTRL);
  await page.type(words);
  await page.key("Enter");
};

await test(async page => {
  await page.size(1280, 900);
  await page.go(`${url}/login`);
  await page.type(process.env.UNOP_TOKEN);
  await page.key("Enter");
  await page.until("location.pathname === '/' && document.querySelectorAll('#nodes article').length === 3");
  await page.until(`${text("#link")}.includes("Live")`);
  const health = (await page.run(text("#health"))).replace(/\s+/g, " ");
  check(health.includes("2 Online") && health.includes("1 Offline") && health.includes("0 Stopped"), health);
  check(await page.run("getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()") === "rgb(1, 2, 3)", "theme.css of ui_dir wins");
  await page.shot("hub-overview");

  // Start a workflow from the drawer of a server, then approve its action from the page.
  await palette(page, "open server two");
  await page.until(`${text("#drawer")}.includes("ask/workflow.py")`);
  await page.run("document.querySelector('[aria-label=\"Run ask\"]').click()");
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until("document.querySelectorAll('#needs article').length === 1");
  const card = await page.run(text("#needs article"));
  check(card.includes("two: ask") && card.includes("Cannot be undone"), card);
  await page.until(`${text("#drawer")}.includes("WAITING")`);
  await page.shot("hub-drawer");
  // The approval in the details of a run goes to the correct server and workspace.
  const seen_before = page.requests.length;
  check(await page.run("document.querySelector('#drawer .approval').innerText").then(item => item.includes("two: ask")), "the place in the details");
  check(!page.requests.slice(0, seen_before).some(url => url.includes("undefined")), "no request to a workspace without a name");
  await palette(page, "approve note");
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until(`${text("#drawer")}.includes("Done") && ${text("#drawer")}.includes("APPROVED")`);
  await page.run("for (const item of document.querySelectorAll('#drawer details')) item.open = true");
  await page.until(`${text("#drawer")}.includes("run.SUCCEEDED")`);
  await page.run(press("#drawer", "Replay"));
  await page.until(`${text(".toasts")}.includes("Replayed")`);
  await page.key("Escape");

  // Filter, query, and SQL.
  await page.run("document.querySelector('#runs-filter').focus()");
  await page.type("one");
  await page.until(`${text("#runs")}.includes("No run matches")`);
  await page.click("#tab-query");
  await page.run("document.querySelector('#ask [name=group_by]').value = 'state'; document.querySelector('#ask [name=duration]').checked = true; document.querySelector('#ask button').click()");
  await page.until(`${text("#answer")}.includes("SUCCEEDED") && ${text("#answer")}.includes("off: not complete") && ${text("#answer")}.includes("unop-hub query --group-by 'state' --duration")`);
  await page.shot("hub-query");
  await page.click("#sql");
  await page.until("document.activeElement.id === 'drawer-title'");
  await page.run(press("#drawer", "Read"));
  await page.until(`${text("#drawer")}.includes("SUCCEEDED")`);
  await page.shot("hub-sql");
  await page.run("document.querySelector('#statement').value = 'DELETE FROM runs'");
  await page.run(press("#drawer", "Read"));
  await page.until("document.querySelector('#drawer .danger')");
  check(page.problems.length === 1 && page.problems.pop().includes("/api/sql"), "only the refused statement gives an error");
  await page.key("Escape");

  // The filter for a workspace, and a stop of one workspace only.
  await page.run("document.querySelector('#tab-overview').click(); document.querySelector('#runs-filter').value = ''; document.querySelector('#runs-filter').dispatchEvent(new Event('input'))");
  await page.until(`${text("#runs")}.includes("ask")`);
  await palette(page, "show workspace lab");
  await page.until(`${text("#runs")}.includes("No run matches") && document.querySelector('#workspace').value === 'lab'`);
  await palette(page, "stop everything on one/lab");
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until(`${text("#nodes")}.includes("lab: stopped") && ${text("#nodes")}.includes("Allow runs again: lab") && !${text("#nodes")}.includes("default: stopped")`);
  await page.shot("hub-workspaces");
  await page.run(press("#nodes", "Allow runs again: lab"));
  await page.until(`!${text("#nodes")}.includes("lab: stopped")`);

  // Stop everything: the page says that one server did not confirm.
  await page.click("#kill-all");
  await page.run("document.querySelector('dialog[open] button[value=yes]').click()");
  await page.until(`${text(".toasts")}.includes("NOT all servers confirmed the stop")`);
  await page.run("document.querySelector('#tab-overview').click()");
  await page.until(`${text("#health")}.replace(/\\s+/g, " ").includes("2 Stopped")`);

  await page.size(375, 812);
  check(await page.run("document.documentElement.scrollWidth <= innerWidth"), "no sideways scroll");
  await page.shot("hub-mobile");

  // A person who can only read: the name, and no button that the server would refuse.
  await page.size(1280, 900);
  await page.click("#sign-out");
  await page.until("location.pathname === '/login' && document.readyState === 'complete'");
  await page.type(process.env.VERA_TOKEN);
  await page.key("Enter");
  await page.until(`${text("#nodes")}.includes("Workflows")`);
  check(await page.run(text("#user")) === "Signed in as vera", "the name");
  const seen = await page.run("[...document.querySelectorAll('button')].filter(item => item.checkVisibility()).map(item => item.innerText.trim())");
  check(!seen.some(label => ["Stop everything", "Run", "Approve", "Deny", "Resume"].includes(label) || label.startsWith("Allow runs again")), `only reading: ${seen.join(" | ")}`);
});
