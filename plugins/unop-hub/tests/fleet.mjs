// 100 servers below 4 hubs, in a real browser. test_fleet_page.py starts them.
import { check, looks, payload, test } from "../../unop-ui/tests/browser.mjs";

const url = process.env.UNOP_URL;
const there = selector => `document.querySelector(${JSON.stringify(selector)})`, text = selector => `(${there(selector)}?.innerText ?? "")`;
const cells = "document.querySelectorAll('#map .cell').length";
const press = (scope, label) => `[...document.querySelectorAll(${JSON.stringify(scope + " button")})].find(item => item.innerText.trim() === ${JSON.stringify(label)} && item.checkVisibility()).click()`;
const set = (name, value) => `(() => { const item = document.querySelector("#fleet-filter").elements[${JSON.stringify(name)}]; if (item.type === "checkbox") item.checked = ${JSON.stringify(value)}; else item.value = ${JSON.stringify(value)}; const from = performance.now(); item.dispatchEvent(new Event("input", { bubbles: true })); document.body.offsetHeight; return performance.now() - from; })()`;
const yes = "document.querySelector('dialog[open] button[value=yes]').click()";

await test(async page => {
  await page.size(1440, 900);
  await page.go(`${url}/login`);
  await page.type(process.env.UNOP_TOKEN);
  await page.key("Enter");
  await page.until(`${cells} === 100`);
  await page.run("performance.setResourceTimingBufferSize(9999)");  // the page asks again every 3 s
  await page.click("#tab-fleet");
  await page.until(`${there("#map > svg path")} && !${there("#needs")}.checkVisibility()`);
  check(await page.run("document.querySelectorAll('#map .region').length === 4 && document.querySelectorAll('#map > svg path').length === 4"), "one block and one line for each hub");
  await looks(page, "fleet");

  // The filters, each below 100 ms with the layout.
  const times = [];
  const filter = async (name, value, test) => {
    times.push(await page.run(set(name, value)));
    const [count, all] = await page.run(`[${cells}, [...document.querySelectorAll("#map .cell")].map(item => item.getAttribute("aria-label"))]`);
    check(count > 0 && count < 100 && all.every(test), `${name} ${value}: ${count} ${all.slice(0, 3)}`);
    times.push(await page.run(set(name, typeof value === "boolean" ? false : "")));
    check(await page.run(cells) === 100, "all servers are back");
  };
  await filter("words", "amer-0", label => label.startsWith("amer.amer-0"));
  await filter("health", "offline", label => label.includes("Does not answer"));
  await filter("health", "check", label => label.includes("Needs a check"));
  await filter("waits", true, label => label.includes("open approval"));
  await filter("region", "apac", label => label.startsWith("apac."));
  console.log(`100 servers: a filter takes at most ${Math.max(...times).toFixed(1)} ms`);
  check(Math.max(...times) < 100, times.join());

  // Keys, then down: hub, server, workflow.
  await page.run("document.activeElement.blur()");
  await page.key("j");
  check(await page.run("document.activeElement.dataset.key") === "region emea", "j goes to the first row");
  await page.key("Enter");
  await page.until(`${cells} === 26 || ${cells} === 25`);
  check((await page.run(text("#crumbs"))).includes("emea"), "the way back");
  await page.shot("fleet-region");
  await page.click('[data-key="cell emea.shop"]');
  await page.until(`${text("#drawer")}.includes("restock/workflow.py")`);
  await page.run(`[...document.querySelectorAll("#drawer summary")].find(item => item.innerText === "Connections and packs").click()`);
  await page.until(`${text("#drawer")}.includes("pack packs/shop.toml")`);
  await page.shot("fleet-server");
  await page.click('[aria-label="Graph of restock"]');
  await page.until(`document.querySelectorAll("#studio .node").length > 5`);
  check(!await page.run(`${there("#studio-settings")}.closest(".studio").innerText.includes("New workflow")`), "to read only");
  await page.until(`${text("#studio .studio-status")}.includes("no problem") || ${text("#studio .studio-status")}.includes("warning")`);

  // Run it from the hub, and approve each action in the details of the run. The address needs the server and the workspace.
  await page.run(`document.querySelector("#tab-fleet").click()`);
  await page.click('[data-key="cell emea.shop"]');
  await page.until(`${there('[aria-label="Run restock"]')}`);
  await page.click('[aria-label="Run restock"]');
  await page.until(there("#confirm-title") + "?.checkVisibility()");
  await page.run(yes);
  await page.until(`${there("#drawer .approval")} && ${text("#drawer .approval")}.includes("/v1/orders")`);
  await page.shot("fleet-approval");
  await page.click("#drawer [data-key=trace]");
  await page.until(`${there('#studio [data-node="step:order"]')}?.classList.contains("waiting") && document.querySelector("#studio path.flow")`);
  await payload(page, "hub with studio");
  await looks(page, "studio-live");
  await page.run(`document.querySelector("#tab-runs").click()`);
  await page.until(there('#runs [data-key^="run emea.shop"]'));  // three levels, and each one asks the next one every 3 s
  await page.run(`document.querySelector('#runs [data-key^="run emea.shop"]').click()`);
  await page.until(there("#drawer .approval"));
  await page.run(press("#drawer .approval", "Approve"));
  await page.until(`${text("#drawer .approval")}.includes("/v1/messages")`);
  await page.run(press("#drawer .approval", "Approve"));
  await page.until(`${text("#drawer")}.includes("Done") && !${there("#drawer .approval")}`);
  check(!page.requests.some(item => item.includes("undefined")), "each address has its server and its workspace");
  await page.shot("fleet-run-done");
  await page.run(press("#drawer", "Rollback"));
  await page.until(there("#confirm-title") + "?.checkVisibility()");
  await page.run(yes);
  await page.until(`${text("#drawer")}.includes("Undone")`);
  await page.click("#drawer [data-key=trace]");
  await page.until(`${there('#studio [data-node="step:order"]')}?.classList.contains("undone") && document.querySelector("#studio path.back")`);
  await page.run(press("#studio .studio-modes", "Split"));
  await page.click('#studio [data-node="step:order"] button');
  await page.until(`${text("#studio .studio-code")}.includes("Look first") && document.querySelectorAll("#studio .line.here").length > 5`);
  await looks(page, "studio-rollback");
  await page.key("Escape");

  // An action without an answer: a person looks at the other system and answers here.
  await page.run(`fetch("/api/nodes/emea.shop/runs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: "restock/workflow.py", vars: { lose: "yes" } }) }).then(reply => reply.status)`);
  await page.run(`document.querySelector("#tab-approvals").click()`);
  await page.until(`${text("#needs")}.includes("/v1/lost")`);
  await looks(page, "approvals");
  await page.run(`[...document.querySelectorAll("#needs article")].find(item => item.innerText.includes("/v1/lost")).querySelector("button").click()`);
  await page.run(`document.querySelector("#tab-runs").click()`);
  await page.until(`${text('#runs [data-key^="run emea.shop"]')}.includes("Needs a check")`);
  await page.run(`document.querySelector('#runs [data-key^="run emea.shop"]').click()`);
  await page.until(`${text("#drawer")}.includes("Was this done?")`);
  await page.shot("fleet-settle");
  await page.run(press("#drawer", "It was done"));
  await page.until(there("#confirm-title") + "?.checkVisibility()");
  await page.run(yes);
  await page.until(`${text("#drawer .approval")}.includes("/v1/messages")`);
  await page.run(press("#drawer .approval", "Approve"));
  await page.until(`${text("#drawer")}.includes("Done") && !${there("#drawer .approval")}`);
  await page.key("Escape");
  await page.run(`document.querySelector("#tab-metrics").click()`);
  await page.until(`${text("#numbers")}.includes("94 of 100")`);
  await looks(page, "hub-metrics");
  await page.run(`document.querySelector("#tab-overview").click()`);
  await looks(page, "hub-overview");
});
