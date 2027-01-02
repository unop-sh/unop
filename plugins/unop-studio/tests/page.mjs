// The studio in a real browser, with the real server and real files. test_studio.py starts it.
import { check, looks, payload, test } from "../../unop-ui/tests/browser.mjs";
import { readFileSync, writeFileSync } from "node:fs";
import { taken } from "../unop_studio/ui/layout.js";

const url = process.env.UNOP_URL, work = process.env.UNOP_WORK, CTRL = 2, file = name => readFileSync(`${work}/triage/${name}`, "utf8");
const text = selector => `document.querySelector(${JSON.stringify(selector)}).innerText`;
const node = id => `[data-node="${id}"]`, there = selector => `document.querySelector(${JSON.stringify(selector)})`;
const fill = (form, name, value) => `(() => { const item = document.querySelector('[data-form="${form}"]').elements[${JSON.stringify(name)}]; item.focus(); item.value = ${JSON.stringify(value)}; })()`;
const submit = form => `document.querySelector('[data-form="${form}"]').requestSubmit()`;

// The path of a run, without a page: the short edge around a step that ran was not used.
{
  const graph = { nodes: [], edges: [["step:a", "step:b"], ["step:a", "step:c"], ["step:b", "step:c"], ["step:c", "end"], ["step:a", "end"]] };
  const run = (...steps) => taken(graph, { state: "SUCCEEDED", steps: steps.map(step => ({ step })) }).edges.map(edge => `${edge[0]}>${edge[1]}`).join(" ");
  check(run("a", "b", "c") === "step:a>step:b step:b>step:c step:c>end" && run("a", "c") === "step:a>step:c step:c>end" && run("a") === "step:a>end", run("a", "b", "c"));
}

await test(async page => {
  await page.size(1440, 900);
  await page.go(`${url}/login`);
  await page.type(process.env.UNOP_TOKEN);
  await page.key("Enter");

  // The studio shows first. Each part has a card, and no card is on a different one.
  await page.until(`document.querySelectorAll(".node").length === 9`);
  check(await page.run(`${there("#tab-panel-studio")}.getAttribute("aria-selected")`) === "true", "the studio is the first view");
  check(await page.run(`(() => { const boxes = [...document.querySelectorAll(".node")].map(item => item.getBoundingClientRect());
    return boxes.every((a, i) => a.width > 20 && boxes.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)); })()`), "no card covers a different card");
  check(await page.run(`[...document.querySelectorAll("path[data-edge]")].every(item => /^M[-\\d.]/.test(item.getAttribute("d")) && !item.getAttribute("d").includes("NaN"))`), "each edge has a path");
  const make = await page.run(text(node("step:make")));
  for (const word of ["POST https://api.example.com/v1/items", "ASK", "undo: close", "env://API_TOKEN"]) check(make.includes(word), `${word} in ${make}`);
  check((await page.run(text(node("step:read")))).includes("ALLOW"), "the gate of a read");
  await payload(page, "daemon with studio");
  await looks(page, "studio-graph");

  // The summary, and a new workflow from a template. The new file is the only change.
  await page.click("#studio-settings");
  await page.until(`${text(".studio-inspector")}.includes("In plain words")`);
  check((await page.run(text(".studio-inspector .summary"))).includes("the web service api.example.com"), "the summary names the place");
  await page.key("Escape");
  await page.click(".studio-bar [data-key='new-workflow']");
  await page.until(`${text(".studio-inspector")}.includes("ssh-remediation")`);
  await page.run("document.querySelector('.studio-inspector [data-key=\"template parallel-checks\"]').click(); document.querySelector('.studio-inspector [data-key=starter-name]').focus()");
  await page.type("my-checks");
  await page.shot("studio-new");
  await page.key("Enter");
  await page.until(`${there(".studio-bar select")}.value === "my-checks/workflow.py" && document.querySelector('[data-node="step:check_api"]')`);
  check(readFileSync(`${work}/my-checks/workflow.py`, "utf8").includes('# name = "my-checks"'), "the file has the new name");
  await page.run(`(() => { const item = ${there(".studio-bar select")}; item.value = "triage/workflow.py"; item.dispatchEvent(new Event("change")); })()`);
  await page.until(`document.querySelectorAll(".node").length === 9`);

  // Pan, zoom, and keys.
  const transform = `${there(".studio-plane")}.style.transform`, before = await page.run(transform);
  await page.send("Input.dispatchMouseEvent", { type: "mouseWheel", x: 700, y: 500, deltaX: 40, deltaY: 30 });
  await page.until(`${transform} !== ${JSON.stringify(before)}`);
  const moved = await page.run(transform);
  await page.send("Input.dispatchMouseEvent", { type: "mouseWheel", x: 700, y: 500, deltaX: 0, deltaY: -60, modifiers: CTRL });
  await page.until(`${transform}.match(/scale\\((.*)\\)/)[1] > ${moved.match(/scale\((.*)\)/)[1]}`);
  await page.click(".studio-view");
  await page.key("0");
  await page.until(`${transform} === ${JSON.stringify(before)}`);
  await page.click(`${node("step:read")} button`);
  await page.key("Escape");
  check(await page.run(`document.activeElement.closest(".node").dataset.node`) === "step:read", "Escape gives the focus back");
  await page.key("ArrowRight");
  check(await page.run(`document.activeElement.closest(".node").dataset.node`) === "step:judge", "an arrow goes to the next card");
  await page.key("k", CTRL);
  await page.until("document.querySelector('.palette').open");
  await page.type("go to route");
  await page.key("Enter");
  await page.until(`${text(".studio-inspector")}.includes("Routes after judge")`);
  await page.shot("studio-inspector");
  await page.key("Escape");
  await page.click(`${node("step:make")} .undo`);
  await page.until(`${text(".studio-inspector")}.includes("A rollback calls close")`);
  await page.key("Escape");

  // A dry run: the path that it took, the branch, the gate, and the outputs.
  await page.prefer("prefers-reduced-motion", "no-preference");  // this check reads the order of the animation
  await page.run(`window.seen = new Set(); new MutationObserver(() => { for (const item of document.querySelectorAll(".node.active")) seen.add(item.dataset.node); }).observe(${there(".studio-plane")}, { subtree: true, attributes: true })`);
  const during = await page.run(`(() => { document.querySelector("#studio-run").click(); return ${text(".studio-status")}; })()`);
  check(during.includes("is in progress") && !during.includes("works"), `no result before the end: ${during}`);
  await page.until(`${there(".studio-plane")}.classList.contains("complete")`);
  check(await page.run(`[...seen].join(" ")`) === "step:read step:judge step:make step:done", "the cards light in the order of the run");
  const lit = await page.run(`[...document.querySelectorAll("path.taken")].map(item => item.dataset.edge).sort().join(" ")`);
  check(lit === "hook:0>step:make route:judge>step:make step:done>end step:judge>agent:judge:0 step:judge>route:judge step:make>step:done step:read>step:judge", lit);
  check(await page.run(`document.querySelector(".choice.taken").innerText`).then(item => item.includes("otherwise") && item.includes("make")), "the branch");
  check((await page.run(text(node("step:make")))).includes("WOULD ASK") && (await page.run(text(node("step:judge")))).includes('{"risk":"high"}'), "the gate and the output");
  check((await page.run(text(node("step:done")))).includes("<img src=x") && !await page.run("window.pwned"), "an output stays text");
  check((await page.run(text(".studio-status"))).includes("SUCCEEDED") && (await page.run(text(".studio-status"))).includes("Nothing was sent"), "the state");
  await page.shot("studio-dry-run");

  // A change goes to one file, after unop check. The rest of the file stays.
  const routes = file("routes.toml"), source = file("workflow.py");
  await page.click(`${node("route:judge")} button`);
  await page.run(fill("route routes.toml 0", "value", "none"));
  await page.shot("studio-edit");
  await page.run(submit("route routes.toml 0"));
  await page.until(`${there("#studio-diff")}?.innerText.includes('+equals = "none"')`);
  check(file("routes.toml") === routes.replace('"low"', '"none"'), file("routes.toml"));
  await page.shot("studio-diff");
  await page.until(`${text(node("route:judge"))}.includes('risk = "none"')`);
  // The files next to the graph, with a mark at each line that changed since the start.
  await page.run(`[...document.querySelectorAll(".studio-modes button")].find(item => item.innerText === "Code").click()`);
  await page.run(`[...document.querySelectorAll(".studio-files button")].find(item => item.innerText.startsWith("routes.toml")).click()`);
  const marks = await page.run(`["add", "del"].map(name => document.querySelector(".studio-code .line." + name).innerText.trim())`);
  check(marks[0].includes('equals = "none"') && marks[1].includes('equals = "low"') && !await page.run(`${there(".studio-view")}.checkVisibility()`), marks.join(" / "));
  await page.shot("studio-code-diff");
  await page.run(`[...document.querySelectorAll(".studio-modes button")].find(item => item.innerText === "Graph").click()`);
  await page.click("#studio-run");
  await page.until(`${text(".studio-status")}.includes("A person must accept this version first")`);
  check((await page.run(text(".studio-status"))).includes("unop check triage/workflow.py --accept"), "a changed version does not run");
  await page.run(fill("route routes.toml 0", "value", "low"));
  await page.run(submit("route routes.toml 0"));
  await page.until(`${there("#studio-diff")}?.innerText.includes('+equals = "low"')`);
  check(file("routes.toml") === routes, "the file is as it was");

  await page.click(`${node("step:read")} button`);
  await page.run(fill("step", "retries", "4"));
  await page.run(submit("step"));
  await page.until(`${text(node("step:read"))}.includes("4 retries")`);
  check(file("workflow.py") === source.replace("retries=1", "retries=4"), "one number in the Python file");

  // unop check refuses: the files stay, and the message stays too.
  const config = file("config.toml");
  await page.click(`${node("step:make")} .secret`);
  await page.until(`${there("[data-setting='connections api']")}?.open`);
  await page.run(fill("connections api", "methods", "GET"));
  await page.run(submit("connections api"));
  await page.until(`${text(".toasts")}.includes("no file changed")`);
  await page.shot("studio-refused");
  await page.run(`document.querySelector(".toasts button").click()`);
  check(file("config.toml") === config, "the refused change is not in the file");
  check(page.problems.length === 1 && page.problems.pop().includes("409"), "only the refused change gives an error");

  // Each button has its own name, and a save keeps what the person typed in a different form.
  const names = await page.run(`[...document.querySelectorAll(".studio-inspector button[type=submit]")].map(item => item.getAttribute("aria-label"))`);
  check(names.includes("Save connection api") && new Set(names).size === names.length, names.join());
  await page.run(fill("connections api", "secret_ref", "env://TYPED"));
  for (const [value, good] of [["4 EUR", false], ["", false], ["-4.5", true]]) {
    await page.run(fill("vars limit", "value", value));
    check(await page.run(`document.querySelector('[data-form="vars limit"]').checkValidity()`) === good, `a number stays a number: ${value}`);
  }
  await page.run(fill("vars limit", "value", "4"));
  await page.run(submit("vars limit"));
  await page.until(`${there("#studio-diff")}?.innerText.includes("+# limit = 4")`);
  check(await page.run(`document.querySelector('[data-form="connections api"]').elements.secret_ref.value`) === "env://TYPED", "the text in a different form stays");
  check(file("config.toml") === config, "one save changes one file");
  // A file that changed on disk wins.
  writeFileSync(`${work}/triage/config.toml`, config + "# mine\n");
  await page.run(fill("connections api", "secret_ref", "env://OTHER"));
  await page.run(submit("connections api"));
  await page.until(`${text(".toasts")}.includes("changed on disk")`);
  check(file("config.toml") === config + "# mine\n" && page.problems.pop().includes("409"), "no change is lost");

  // The theme of the operator, and a small window.
  check(await page.run(`getComputedStyle(document.querySelector("#studio-run")).backgroundColor`) === "rgb(190, 160, 255)", "theme.css gives the color");
  check(await page.run(`getComputedStyle(document.querySelector(".studio-bar")).outlineStyle`) === "dotted", "a file in ui_dir replaces a file of the panel");
  await page.size(390, 800);
  check(await page.run("document.documentElement.scrollWidth <= innerWidth"), "a small window has no scroll to the side");
  await page.shot("studio-small");
});
