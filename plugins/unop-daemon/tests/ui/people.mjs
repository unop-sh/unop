// A payment that needs two persons, in a real browser with the real servers. test_people.py starts them.
import { check, test } from "../../../unop-ui/tests/browser.mjs";
import { readFileSync, writeFileSync } from "node:fs";

const url = process.env.UNOP_URL, file = `${process.env.UNOP_WORK}/pay/workflow.py`;
const text = selector => `(document.querySelector(${JSON.stringify(selector)})?.innerText ?? "")`;
const buttons = "[...document.querySelectorAll('button')].filter(item => item.checkVisibility()).map(item => item.innerText.trim())";
const press = (scope, label) => `[...document.querySelectorAll(${JSON.stringify(`${scope} button`)})].find(item => item.innerText.trim() === ${JSON.stringify(label)}).click()`;

await test(async page => {
  await page.size(1280, 1000);
  /** Type the token at the sign-in page. rights: which of these buttons the page offers. */
  async function enter(name, rights) {
    await page.until(`location.pathname === "/login" && ${text("#where")}.includes("separate token")`);
    await page.type(process.env[`${name.toUpperCase()}_TOKEN`]);
    await page.key("Enter");
    await page.until(`${text("#user")} === "Signed in as ${name}" && ${text("#link")}.includes("Live") && !${text("main")}.includes("Loading")`);
    const seen = await page.run(buttons);
    for (const [label, there] of Object.entries(rights)) check(seen.includes(label) === there, `${name}: the button ${label} is ${there ? "present" : "absent"}: ${seen.join(" | ")}`);
  }
  async function leave() {
    await page.click("#sign-out");
    await page.until("location.pathname === '/login' && document.readyState === 'complete'");
    check(await refused("/api/runs") === 401, "the cookie is gone");
  }
  /** Send a request without the page, as a person with the developer tools. Return the status of the refusal. */
  async function refused(path, body) {
    const status = await page.run(`fetch(${JSON.stringify(path)}, ${JSON.stringify(body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {})}).then(reply => reply.status)`);
    await page.until("true");
    const left = page.problems.filter(line => !line.includes(`status of ${status}`));  // the browser reports the refusal that this test wants
    page.problems.splice(0, page.problems.length, ...left);
    return status;
  }

  // The administrator starts from a template and reads the summary.
  await page.go(`${url}/login`);
  await enter("admin", { "New workflow": true, "Stop everything": true });
  await page.run(press("#workflows", "New workflow"));
  await page.until(`${text("#drawer")}.includes("quorum-approval")`);
  await page.run("document.querySelector('[data-key=\"template quorum-approval\"]').click(); document.querySelector('#drawer [data-key=starter-name]').focus()");
  await page.shot("people-starter");
  await page.type("pay");
  await page.key("Enter");
  await page.until(`${text("#drawer")}.includes("In plain words")`);
  const summary = await page.run(text("#drawer .summary"));
  for (const words of ["the web service payments.example.com", "cannot be undone", "2 approvals from different persons or systems are necessary"]) check(summary.includes(words), `${words} in ${summary}`);
  await page.shot("people-summary");
  writeFileSync(file, readFileSync(file, "utf8").replace("https://payments.example.com", process.env.PAYMENTS));

  // The studio: the graph, a node with its gate, and a change that goes to the file and back.
  await page.run(`document.querySelector("#tab-panel-studio").click()`);
  check(await page.run("document.querySelector('#drawer').inert"), "the old plan does not stay next to the studio");
  await page.until("document.querySelector('[data-node=\"step:release\"]')");
  check((await page.run(text('[data-node="step:release"]'))).includes("/release"), "the studio shows the request");
  check((await page.run(text('[data-node="step:release"] .quorum'))).includes("2 PEOPLE"), "the studio shows how many persons must approve");
  const edit = async value => {
    await page.click('[data-node="step:check"] button');
    await page.until("document.querySelector('[data-form=step]')");
    await page.run(`(() => { const form = document.querySelector('[data-form=step]'); form.old = true; form.elements.retries.value = ${value}; form.requestSubmit(); })()`);
    for (let count = 0; count < 200 && readFileSync(file, "utf8").includes("retries=2") !== (value === 2); count++) await new Promise(resolve => setTimeout(resolve, 50));
    await page.until(`(form => form && !form.old && form.elements.retries.value === "${value}")(document.querySelector('[data-form=step]'))`, "the new form after the answer");
  };
  const before = readFileSync(file, "utf8");
  await edit(2);
  check(readFileSync(file, "utf8").includes("retries=2"), "the change is in the file");
  await page.shot("people-studio");
  await edit(0);
  check(!readFileSync(file, "utf8").includes("retries=2") && readFileSync(file, "utf8").split("\n").length === before.split("\n").length, "the change is out of the file");
  await page.key("Escape");
  await leave();

  // The requester starts it, and can neither make a workflow nor approve.
  await enter("requester", { "New workflow": false, "Stop everything": false, Run: true });
  check(await refused("/api/workflows", { name: "other", template: "minimal" }) === 403, "the server refuses the requester too");
  await page.run(press("#workflows", "Run"));
  await page.until(`${text("#drawer")}.includes("Waiting for an approval") && ${text("#needs")}.includes("0 of 2 distinct principals approved")`);
  check((await page.run(text("#needs"))).includes("A person with the right to approve must answer"), "the requester sees why there is no button");
  const approval = await page.run("fetch('/api/approvals').then(reply => reply.json()).then(items => `/api/approvals/${items[0].approval_id}`)");
  check(await refused(approval, { grant: true }) === 403, "the requester cannot approve");
  await leave();

  await enter("viewer", { Run: false, Approve: false, Deny: false, "New workflow": false, "Stop everything": false });
  check(await refused(approval, { grant: true }) === 403 && await refused(approval, { grant: false }) === 403, "the viewer cannot answer");
  await page.click("#tab-panel-studio");
  await page.until("document.querySelector('[data-node=\"step:check\"]')");
  await page.click('[data-node="step:check"] button');
  await page.until("document.querySelector('[data-form=step]')");
  check(await page.run("[...document.querySelector('[data-form=step]').elements].every(item => item.disabled) && !document.querySelector('#studio-run').checkVisibility()"), "the studio is read-only for the viewer");
  check(await page.run("(([title, form]) => form.top - title.bottom < 120)([document.querySelector('.studio-inspector h2'), document.querySelector('[data-form=step]')].map(item => item.getBoundingClientRect()))"), "a short form starts below its title");
  await page.shot("people-viewer");
  await page.key("Escape");
  await leave();

  // Alice approves one time. Her second answer does not count.
  await enter("alice", { Approve: true, Deny: true, Run: false });
  await page.run(press("#needs", "Approve"));
  await page.until(`${text("#needs")}.includes("1 of 2 distinct principals approved: alice") && ${text("#needs")}.includes("A different person must give the next approval")`);
  check(!(await page.run(buttons)).includes("Approve"), "no second Approve for alice");
  check(await refused(approval, { grant: true }) === 409, "the server refuses the second vote of alice");
  check((await page.run(text("#needs"))).includes("1 of 2"), "it is still one approval");
  await page.shot("people-alice");
  await leave();

  // Bob is the second person. The page shows the times and who approved.
  await enter("bob", { Approve: true });
  await page.run(press("#needs", "Approve"));
  await page.until(`${text("#runs")}.includes("Done")`);
  await page.click(".runs button");
  await page.until(`${text("#drawer")}.includes("pay-1001 is released")`);
  const view = await page.run(text("#drawer")), run = await page.run("fetch('/api/runs').then(reply => reply.json()).then(items => items[0])");
  check(run.exec_ms > 0 && run.wait_ms > 0 && /Worked for \d.*Waited \d.*for a person/.test(view), `the times: ${run.exec_ms} ${run.wait_ms} ${view}`);
  check(/Decided by compose \(quorum 2\/3: terminal \(alice \(uid:\d+\)\), terminal#2 \(bob \(uid:\d+\)\)\)/.test(view), `the receipt: ${view}`);
  await page.shot("people-done");
  await page.key("Escape");
  await page.size(375, 800);
  check(await page.run("document.documentElement.scrollWidth <= 375"), "the header fits a phone");
  await page.shot("people-phone");
  await leave();
  console.log(JSON.stringify({ exec_ms: run.exec_ms, wait_ms: run.wait_ms }), view.match(/Worked for.*/)[0], view.match(/Decided by.*/)[0]);
});
