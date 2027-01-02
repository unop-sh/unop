// The studio. The files on the server are the only state: this page shows them, and each change goes back to one file.
import { edges_path, place, taken } from "./layout.js";
import { approval } from "/run.js";
import { icon } from "/kit.js";
import { starter, starter_button, summary_card } from "/starter.js";

const GATE = { allow: "ok", ask: "warn", deny: "danger", unknown: "muted" };
const KIND = { step: "step", route: "route", subflow: "subflow", hook: "hook", agent: "agent call", end: "end" };
const SIGNS = [["", "always"], ["equals", "is equal to"], ["in", "is in the list"], ["gt", "is more than"], ["lt", "is less than"], ["exists", "exists"], ["absent", "is absent"]];
const ICON = { step: "flow", route: "route", subflow: "fleet", hook: "hook", agent: "agent" };
const EVENTS = ["run.start", "run.end", "step.before", "step.after", "agent.before", "agent.after", "call.before", "call.after", "steer.received"];
const many = (count, one, more = `${one}s`) => `${count} ${count === 1 ? one : more}`;
const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const svg = (tag, options) => { const node = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [name, value] of Object.entries(options)) node.setAttribute(name, value); return node; };
// A text that is also JSON gets quotes, so that "7" and 7 stay different.
const show = value => { if (typeof value !== "string") return JSON.stringify(value) ?? ""; try { JSON.parse(value); return JSON.stringify(value); } catch { return value; } };
const NUMBER = { required: true, pattern: "-?[0-9]+(\\.[0-9]+)?([eE][+\\-]?[0-9]+)?", title: "This value is a number. Write digits only, for example 250 or 99.5" };  // "250 EUR" is a text, and a request would send it
const read = text => { try { return JSON.parse(text); } catch { return text; } };

/** Colors for one line of Python or TOML. [class, text] */
const TOKENS = /(#.*$)|("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(^\s*@[\w.]+|^\s*\[.*\]\s*$)|\b(async|await|def|class|return|if|elif|else|for|while|in|not|and|or|import|from|try|except|finally|with|as|raise|None|True|False|true|false|pass|lambda)\b/g;
function tokens(line) {
  const found = [];
  let from = 0;
  for (const item of line.matchAll(TOKENS)) {
    if (item.index > from) found.push(["", line.slice(from, item.index)]);
    found.push([["note", "text", "mark", "word"][item.slice(1).findIndex(part => part !== undefined)], item[0]]);
    from = item.index + item[0].length;
  }
  return [...found, ["", line.slice(from)]].filter(([, text]) => text);
}
/** The lines of a file against its first text: [sign, line, number]. shortcut: one changed block, from the first to the last difference. */
export function compare(before, after) {
  const a = before.split("\n"), b = after.split("\n");
  let start = 0, end = 0;
  while (start < Math.min(a.length, b.length) && a[start] === b[start]) start++;
  while (end < Math.min(a.length, b.length) - start && a[a.length - 1 - end] === b[b.length - 1 - end]) end++;
  const old = a.slice(start, a.length - end).map(line => ["del", line, null]);
  return b.flatMap((line, index) => [...(index === start ? old : []), [index >= start && index < b.length - end ? "add" : "", line, index + 1]]);
}

export default async function (root, { api, base, el, button, pill, toast, confirm, commands, actions }) {
  const can = name => actions.includes(name);
  const style = el("link", { rel: "stylesheet", href: new URL("studio.css", import.meta.url).pathname });
  const styled = new Promise(resolve => { style.addEventListener("load", resolve); style.addEventListener("error", resolve); });
  document.head.append(style);

  const plane = el("div", { class: "studio-plane" }), status = el("p", { class: "studio-status row", role: "status" });
  const body = el("div", { class: "stack" }), title = el("h2", { tabindex: -1 });
  const side = el("aside", { class: "studio-inspector stack", inert: true, "aria-label": "Settings of the selected part" },
    el("div", { class: "row spread" }, title, button("Close", () => close(), { class: "quiet" })), body);
  const code = el("div", { class: "studio-code", role: "region", "aria-label": "Files of the workflow", hidden: true });
  const modes = ["Graph", "Split", "Code"].map(name => button(name, () => show_mode(name), { "aria-pressed": String(name === "Graph"), "data-key": `mode ${name}` }));
  const traces = el("select", { id: "studio-trace", "aria-label": "Run to show on the graph", change: event => trace(event.target.value) }, el("option", { value: "" }, "No run"));
  const view = el("div", { class: "studio-view", role: "region", "aria-label": "Graph of the workflow", tabindex: 0 }, plane, side);
  const files = el("select", { "aria-label": "Workflow", change: event => open(event.target.value) });
  const run_button = button("Dry run", () => dry_run(), { class: "primary", id: "studio-run", hidden: !can("dry-run") });
  const waiting = button("", () => show_waiting(), { id: "studio-waiting", hidden: true });
  root.append(el("div", { class: "studio" }, el("div", { class: "row studio-bar" }, files, run_button, button("Settings", () => inspect("settings"), { id: "studio-settings" }), traces, waiting, can("create") ? starter_button(() => show_side("New workflow", [new_form()])) : null, button("Reload", () => graph ? open(graph.path) : open(files.value), { class: "quiet" }),
    el("div", { class: "row push" }, el("div", { class: "studio-modes", role: "group", "aria-label": "View" }, modes), button("−", () => zoom(1 / 1.25), { "aria-label": "Zoom out", class: "quiet" }), button("+", () => zoom(1.25), { "aria-label": "Zoom in", class: "quiet" }),
      button("Fit", () => fit(), { class: "quiet" }), button("Inspector", () => side.inert ? inspect(selected ?? "settings") : close(), { class: "quiet", id: "studio-side" }))), status, el("div", { class: "studio-panes" }, code, view)));

  let first_source = {}, file = "", traced = "", timer;
  let graph = null, cards = new Map(), places = null, at = { x: 0, y: 0, scale: 1 }, selected = null, opener = null, turn = 0;
  const say = (...parts) => status.replaceChildren(...parts.map(part => part instanceof Node ? part : el("span", {}, part)));

  // Pan and zoom.

  function move(next, smooth = false) {
    at = next;
    plane.classList.toggle("smooth", smooth);
    plane.style.transform = `translate(${at.x}px, ${at.y}px) scale(${at.scale})`;
  }
  function zoom(factor, x = view.clientWidth / 2, y = view.clientHeight / 2, smooth = true) {
    const scale = Math.min(2, Math.max(.2, at.scale * factor)), ratio = scale / at.scale;
    move({ x: x - (x - at.x) * ratio, y: y - (y - at.y) * ratio, scale }, smooth);
  }
  function fit(smooth = true) {
    if (!places) return;
    const { width, height } = places, room = view.clientWidth - 48, scale = Math.min(1, Math.max(.2, Math.min(room / width, (view.clientHeight - 48) / height)));
    move({ x: Math.max(24, (view.clientWidth - width * scale) / 2), y: Math.max(24, (view.clientHeight - height * scale) / 2), scale }, smooth);
  }
  /** Move only if the card is not fully visible. */
  function reveal(id) {
    const box = places.boxes.get(id), covered = side.inert || view.clientWidth < 720 ? 0 : side.offsetWidth, room = view.clientWidth - covered;
    if (!box) return;
    const left = at.x + box.x * at.scale, top = at.y + box.y * at.scale, right = left + box.width * at.scale, bottom = top + box.height * at.scale;
    const x = left < 24 ? 24 - left : right > room - 24 ? Math.max(24 - left, room - 24 - right) : 0, y = top < 24 ? 24 - top : bottom > view.clientHeight - 24 ? Math.max(24 - top, view.clientHeight - 24 - bottom) : 0;
    if (x || y) move({ ...at, x: at.x + x, y: at.y + y }, true);
  }
  view.addEventListener("wheel", event => {
    if (side.contains(event.target)) return;
    event.preventDefault();
    const box = view.getBoundingClientRect();
    if (event.ctrlKey || event.metaKey) zoom(Math.exp(-event.deltaY * .01), event.clientX - box.left, event.clientY - box.top, false);
    else move({ ...at, x: at.x - event.deltaX, y: at.y - event.deltaY });
  }, { passive: false });
  view.addEventListener("pointerdown", event => {
    if (event.button || event.target.closest("button, aside, pre")) return;
    const from = { x: event.clientX - at.x, y: event.clientY - at.y };
    const drag = item => move({ ...at, x: item.clientX - from.x, y: item.clientY - from.y });
    view.setPointerCapture(event.pointerId);
    view.classList.add("moving");
    view.addEventListener("pointermove", drag);
    for (const name of ["pointerup", "pointercancel"]) view.addEventListener(name, () => { view.classList.remove("moving"); view.removeEventListener("pointermove", drag); }, { once: true });
  });
  view.addEventListener("keydown", event => {
    if (event.key === "Escape" && !side.inert) { event.stopPropagation(); return close(); }
    if (side.contains(event.target) || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "+" || event.key === "=") zoom(1.25);
    else if (event.key === "-") zoom(1 / 1.25);
    else if (event.key === "0") fit();
    else if (event.key.startsWith("Arrow")) go(event.key);
    else return;
    event.preventDefault();
  });
  /** Arrow keys go to the nearest card in that direction. */
  function go(key) {
    const id = [...cards].find(([, card]) => card.contains(document.activeElement))?.[0], here = places?.boxes.get(id);
    if (!here) return focus(graph?.nodes[0]?.id);
    const along = graph.edges.find(edge => key === "ArrowRight" ? edge[0] === id : key === "ArrowLeft" && edge[1] === id);  // left and right follow the lines
    if (along) return focus(along[key === "ArrowRight" ? 1 : 0]);
    const [dx, dy] = { ArrowRight: [1, 0], ArrowLeft: [-1, 0], ArrowDown: [0, 1], ArrowUp: [0, -1] }[key];
    const middle = box => [box.x + box.width / 2, box.y + box.height / 2], [x, y] = middle(here);
    const near = [...places.boxes].map(([id, box]) => { const [a, b] = middle(box), along = (a - x) * dx + (b - y) * dy, across = Math.abs((a - x) * dy) + Math.abs((b - y) * dx); return { id, along, far: along + 2 * across }; })
      .filter(item => item.along > 8).sort((a, b) => a.far - b.far)[0];
    if (near) focus(near.id);
  }
  function focus(id) {
    if (!cards.has(id)) return;
    cards.get(id).querySelector("button").focus({ preventScroll: true });
    reveal(id);
  }

  // Cards.

  const gate = value => el("span", { class: `pill ${GATE[value] ?? "muted"}`, title: "The decision of the policy now" }, value.toUpperCase());
  const undo_link = row => row.undo ? button([icon("approve"), ` undo: ${row.undo}`], () => inspect(`undo:${row.undo}`), { class: "undo", title: "A rollback calls this handler" }) : row.irreversible ? el("span", { class: "tag danger", title: "This action cannot be undone" }, "no undo") : null;
  const request = row => el("li", { "data-request": `${row.op} ${row.target}` }, el("code", {}, `${row.op} ${row.target}`),
    el("span", { class: "tag", title: row.pack ? `Connection ${row.connection}, from the pack ${row.pack}` : `Connection ${row.connection}` }, icon("link"), row.connection, row.pack ? ` · ${row.pack.split("/").pop().replace(/\.toml$/, "")}` : null),
    gate(row.gate), row.gate === "ask" && graph.rules.length ? el("span", { class: "pill warn quorum", title: graph.rules.join("; ") }, icon("key"), graph.rules[0].match(/^\d+/) ? `${graph.rules[0].match(/^\d+/)[0]} PEOPLE` : "RULE") : null, undo_link(row),
    row.secret_ref ? button(row.secret_ref, () => inspect("settings", `connections ${row.connection}`), { class: "secret", title: "Reference to a secret. The value is not in a file" }) : null);
  const result = id => el("pre", { class: "result", "data-result": id, hidden: true });
  function contents(node) {
    switch (node.kind) {
      case "step": {
        const { retries, scope } = node.settings, notes = [retries ? many(retries, "retry", "retries") : "", scope === "workflow" ? "result is shared by runs" : ""].filter(Boolean);
        return [notes.length ? el("p", { class: "muted" }, notes.join(", ")) : null, node.requests.length ? el("ul", {}, node.requests.map(request)) : null, result(node.id)];
      }
      case "route": return [el("ul", {}, node.rows.map(row => el("li", { class: "choice", "data-to": [row.to].flat().join(" ") }, el("span", {}, row.text), el("span", {}, `→ ${[row.to].flat().join(" + ")}`),
        Array.isArray(row.to) ? el("span", { class: "muted" }, `${row.join === "any" ? "first that succeeds" : "all"}${row.join_to ? ` → ${row.join_to}` : ""}`) : null)))];
      case "subflow": return [el("p", { class: "muted" }, `${many(node.steps.length, "step")}: ${node.steps.join(", ")}`), node.requests.length ? el("ul", {}, node.requests.map(request)) : null, result(node.id)];
      case "hook": return [el("p", { class: "muted" }, `${node.on} ${node.match}`), el("code", {}, show(node.action)), el("p", { class: "result ok", "data-result": node.id }, "Would start")];
      case "agent": return [node.prompt ? el("p", { class: "muted" }, node.prompt.slice(0, 90)) : null, node.tools.length ? el("ul", {}, node.tools.map(tool => el("li", {}, el("code", {}, tool.tool), gate(tool.gate), undo_link(tool)))) : null];
    }
    return [];
  }
  const label = node => ({ hook: node.on, agent: node.model ?? "model", route: `after ${node.name}`, end: "end" }[node.kind] ?? node.name);
  function card(node) {
    const item = el("article", { class: `node ${node.kind}`, "data-node": node.id }, node.kind === "end" ? button("end", () => {}, { class: "node-title", "aria-label": "End of the workflow" })
      : button("", () => inspect(node.id), { class: "node-title", "aria-label": `${KIND[node.kind]} ${label(node)}`, "data-key": `node ${node.id}` }), ...contents(node));
    if (node.kind !== "end") item.firstChild.append(icon(ICON[node.kind]), el("span", { class: "node-name" }, label(node)), el("span", { class: "node-kind" }, KIND[node.kind]), el("span", { class: "dot state", "aria-hidden": "true" }));
    return item;
  }

  function draw() {
    const agents = graph.nodes.filter(node => node.kind === "step").flatMap(step => step.agents.map((agent, index) => ({ ...agent, kind: "agent", id: `agent:${step.name}:${index}`, step: step.id })));
    const nodes = [...graph.nodes, ...agents];
    cards = new Map(nodes.map(node => [node.id, card(node)]));
    plane.className = "studio-plane";
    delete plane.dataset.run;
    plane.replaceChildren(...cards.values());
    arrange(nodes);
    if (selected) cards.get(selected)?.classList.add("open");
    draw_code();
  }

  // The files next to the graph. A change since you opened the workflow has a mark at each line.

  function show_mode(name) {
    for (const item of modes) item.setAttribute("aria-pressed", String(item.textContent === name));
    code.parentNode.className = `studio-panes ${name.toLowerCase()}`;
    code.hidden = name === "Graph";
    view.hidden = name === "Code";
    draw_code();
    if (name !== "Code") fit(false);
  }
  function draw_code() {
    if (code.hidden || !graph) return;
    const names = Object.keys(graph.source), rows = item => compare(first_source[item] ?? "", graph.source[item]);
    if (!names.includes(file)) file = names[0];
    const step = graph.nodes.find(node => node.id === selected && node.kind === "step"), here = file === names[0] ? step : null;
    code.replaceChildren(el("div", { class: "studio-files row", role: "group", "aria-label": "File" }, names.map(name => {
      const count = rows(name).filter(([sign]) => sign).length;
      return button(count ? `${name} (${count} changed)` : name, () => { file = name; draw_code(); }, { "aria-pressed": String(name === file), class: "quiet", "data-key": `file ${name}` });
    })), el("pre", { tabindex: 0, "aria-label": file, click: event => {
      const line = Number(event.target.closest(".line")?.dataset.line), node = file === names[0] && graph.nodes.find(node => node.kind === "step" && node.line <= line && line <= node.end);
      if (node && !getSelection().toString()) inspect(node.id);
    } }, rows(file).map(([sign, line, number]) => el("span", { class: `line ${sign} ${here && number >= here.line && number <= here.end ? "here" : ""}`, "data-line": number }, el("span", { class: "number", "aria-hidden": "true" }, number ?? "-"), tokens(line).map(([kind, text]) => kind ? el("span", { class: kind }, text) : text), "\n"))));
    const first = code.querySelector(".here, .add, .del");
    if (first) code.querySelector("pre").scrollTop = first.offsetTop - 40;
  }

  // The path of a real run. A run that is open is read again each 1.5 s.

  const STATE = { SUCCEEDED: "ran", RUNNING: "active", SUSPENDED: "waiting", ABORTING: "active" };
  async function read_runs() {
    const found = (await api(`${base}/runs?limit=50`).catch(() => [])).filter(item => item.workflow === graph?.workflow);
    traces.replaceChildren(el("option", { value: "" }, found.length ? "Show a run" : "No run yet"), ...found.map(item => el("option", { value: item.run_id }, `${item.state} ${new Date(item.created_at * 1000).toLocaleString()}`)));
    traces.value = found.some(item => item.run_id === traced) ? traced : "";
  }
  async function trace(id) {
    clearTimeout(timer);
    traced = id;
    const mine = ++turn;
    if (!id) { draw(); return counts(); }
    let run;
    try { run = await api(`${base}/runs/${encodeURIComponent(id)}`); } catch (error) { if (mine === turn) say(el("span", { class: "danger" }, `The run is not available: ${error.message}`)); return; }
    if (mine !== turn) return;
    if (JSON.stringify(run) !== plane.dataset.run) paint(run);
    const open = ["RUNNING", "WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR", "ROLLING_BACK"].includes(run.state);
    if (open) timer = setTimeout(() => { if (mine === turn && root.isConnected) trace(id); }, root.hidden || document.hidden ? 5000 : 1500);
  }
  function paint(run) {
    draw();
    const steps = run.steps.filter(item => !/^(undo|hook):/.test(item.step)), { order, edges } = taken(graph, { ...run, steps }), undone = new Set();
    for (const { id, steps } of order) {
      const last = steps.at(-1), item = cards.get(id), out = item?.querySelector("pre.result"), calls = steps.flatMap(step => step.calls ?? []);
      if (!item) continue;
      const back = calls.some(call => ["UNDONE", "UNDOING"].includes(call.state)), unknown = calls.some(call => call.state === "UNKNOWN");
      if (back) undone.add(id);
      item.classList.add(...(back ? ["ran", "undone"] : unknown ? ["ran", "failed"] : [STATE[last.state] ?? "ran", ...(last.state.startsWith("FAILED") ? ["failed"] : [])]));
      if (out) { out.hidden = false; out.textContent = [back ? "Undone" : unknown ? "The result is not known" : { SUCCEEDED: last.cached ? "Saved result" : "Done", RUNNING: "Works now", SUSPENDED: "Waits for a decision" }[last.state] ?? `Failed: ${last.error ?? ""}`, last.duration_s == null ? "" : `${last.duration_s.toFixed(1)} s`, last.attempt > 1 ? `attempt ${last.attempt}` : ""].filter(Boolean).join(", "); }
    }
    arrange([...cards.keys()].map(id => graph.nodes.find(node => node.id === id) ?? agent_node(id)));
    plane.dataset.run = JSON.stringify(run);
    plane.classList.add("running", "traced");
    for (const [from, to, target] of edges) {
      light(from, to);
      const line = [...plane.querySelectorAll("path[data-edge]")].find(item => item.dataset.edge === `${from}>${to}`), item = cards.get(target);
      const moves = undone.has(target) ? "back" : to === target && item?.matches(".active, .waiting") ? "flow" : "";
      if (!line || !moves) continue;
      line.classList.add(moves);
      line.removeAttribute("pathLength");  // the dashes are in pixels
    }
    if (run.state === "SUCCEEDED") cards.get("end")?.classList.add("ran");
    const tone = { SUCCEEDED: "ok", FAILED: "danger", NEEDS_OPERATOR: "danger", ROLLBACK_FAILED: "danger", ROLLED_BACK: "muted" }[run.state] ?? "warn";
    say(el("span", { class: tone }, `Run ${run.run_id}: ${run.state}. ${many(order.length, "part")} of ${graph.nodes.filter(node => ["step", "subflow"].includes(node.kind)).length} started.`), button("Clear", () => { traces.value = ""; trace(""); }, { class: "quiet" }));
  }
  function arrange(nodes) {
    const links = nodes.flatMap(node => node.kind === "hook" ? node.steps.map(step => [node.id, step]) : node.kind === "agent" ? [[node.step, node.id]] : []);
    places = place(nodes, graph.edges, links, id => ({ width: cards.get(id).offsetWidth, height: cards.get(id).offsetHeight }));
    for (const [id, box] of places.boxes) { cards.get(id).style.left = `${box.x}px`; cards.get(id).style.top = `${box.y}px`; }
    const lines = svg("svg", { width: places.width, height: places.height, "aria-hidden": "true" }), marker = svg("marker", { id: "studio-arrow", viewBox: "0 0 8 8", refX: 7, refY: 4, markerWidth: 8, markerHeight: 8, markerUnits: "userSpaceOnUse", orient: "auto" });
    marker.append(svg("path", { d: "M0 0L8 4L0 8z" }));
    lines.append(marker, ...graph.edges.map(([from, to]) => svg("path", { d: edges_path(places, from, to), pathLength: 1, "data-edge": `${from}>${to}`, "marker-end": "url(#studio-arrow)" })),
      ...links.map(([from, to]) => svg("path", { d: edges_path(places, from, to, true), class: "link", "data-edge": `${from}>${to}` })));
    plane.querySelector(":scope > svg")?.remove();
    plane.prepend(lines);
  }

  // Files.

  function counts() {
    const { problems, warnings } = graph;
    say(...(problems.length ? [el("span", { class: "danger" }, `${many(problems.length, "problem")}: ${problems.join("; ")}`)] : warnings.length ? [button(many(warnings.length, "warning"), () => inspect("settings"), { class: "quiet" })]
      : [el("span", { class: "muted" }, "unop check finds no problem.")]));
  }
  async function open(path) {
    turn++;
    close();
    say("Reading the files");
    try {
      const next = await api(`${base}/panels/studio/graph?path=${encodeURIComponent(path)}`);
      if (graph?.path !== path) first_source = next.source;
      graph = next;
      files.value = path;
      clearTimeout(timer);
      traced = "";
    } catch (error) {
      graph = places = null;
      plane.replaceChildren();
      return say(el("span", { class: "danger" }, `The graph is not available: ${error.message}`));
    }
    draw();
    counts();
    fit(false);
    await Promise.all([read_waiting(), read_runs()]);
  }
  const new_form = () => starter({ api, base, done: async path => { await list(); await open(path); } });
  async function list() {
    const found = await api(`${base}/workflows`);
    files.replaceChildren(...found.map(item => el("option", { value: item.path }, `${item.name} (${item.path})`)));
    return found;
  }

  // The open approvals of this workflow. The card is the card of the first page.

  let open_approvals = [];
  const c = { decide: item => `${base}/approvals/${encodeURIComponent(item.approval_id)}`, name: () => "", refresh: async () => { await read_waiting(); if (side.dataset.shows === "waiting") show_waiting(); } };
  async function read_waiting() {
    if (!can("approve")) return;
    const found = await api(`${base}/approvals`).catch(() => []);
    open_approvals = found.filter(item => item.workflow === graph?.workflow);
    waiting.hidden = !open_approvals.length;
    waiting.textContent = `${many(open_approvals.length, "approval")} waiting`;
  }
  function show_waiting() {
    show_side("Needs you now", open_approvals.length ? open_approvals.map(item => approval(item, c)) : [el("p", { class: "muted" }, "Nothing needs you.")]);
    side.dataset.shows = "waiting";
  }
  const accept = () => pill("command", `unop check ${graph.path} --accept`);
  const changed = item => item.name && (item.tagName === "SELECT" ? item.selectedIndex !== Math.max(0, [...item.options].findIndex(option => option.defaultSelected)) : item.value !== item.defaultValue);
  async function save(form, change) {
    const buttons = [...form.querySelectorAll("button")];
    for (const item of buttons) item.disabled = true;
    try {
      const { diff, graph: next } = await api(`${base}/panels/studio/edit`, { path: graph.path, versions: graph.versions, change });
      if (!diff) return toast("Nothing changed: the file has this value.");
      const forms = () => [...body.querySelectorAll("form")];
      const unsaved = forms().filter(other => other !== form).flatMap(other => [...other.elements].filter(changed).map(item => [other.dataset.form, item.name, item.value]));
      turn++;
      graph = next;
      draw();
      counts();
      inspect(cards.has(selected) || selected === "settings" ? selected : "settings");
      for (const [name, key, value] of unsaved) {  // the other forms keep what the person typed
        const other = forms().find(item => item.dataset.form === name);
        if (!other?.elements[key]) continue;
        other.elements[key].value = value;
        const box = other.closest("details");
        if (box) box.open = true;
      }
      body.prepend(el("div", { class: "stack", id: "studio-diff" }, el("p", { class: "ok" }, `Written to ${diff.split("\n")[0].slice(4)}. ${graph.can_run ? "The new version can run: the operator permits it." : "A person must accept the new version in a terminal before it can run:"}`), graph.can_run ? "" : accept(),
        el("pre", { class: "diff", tabindex: 0, "aria-label": "Difference" }, diff.split("\n").slice(2).map(line => el("span", { class: { "+": "add", "-": "del" }[line[0]] ?? "" }, line + "\n")))));
      title.focus({ preventScroll: true });
      side.scrollTop = 0;
    } catch (error) {
      toast(error.message, { bad: true });
    } finally {
      for (const item of buttons) item.disabled = false;
    }
  }

  // Inspector.

  function close() {
    if (side.inert) return;
    side.classList.remove("open");
    side.inert = true;
    cards.get(selected)?.classList.remove("open");
    document.getElementById("studio-side")?.setAttribute("aria-expanded", "false");
    (cards.get(opener)?.querySelector("button") ?? view).focus({ preventScroll: true });
    selected = null;
  }
  const field = (text, input, wide = false) => el("label", { class: wide ? "wide" : "" }, text, input);
  const input = (name, value, options = {}) => el("input", { name, value: value ?? "", autocomplete: "off", spellcheck: "false", ...options });
  const area = (name, text, options = {}) => el("textarea", { name, rows: 2, spellcheck: "false", ...options }, text);
  const choose = (name, entries, value) => el("select", { name }, entries.map(([key, text]) => el("option", { value: key, selected: key === value }, text)));
  /** make(data) returns the change. Without the right to edit, the fields show the values only. */
  function form(name, fields, make, { remove, locked } = {}) {
    const free = can("edit") && !locked, what = name.trim().replace(/^vars/, "variable").replace(/^connections/, "connection");
    const node = el("form", { class: "stack", "data-form": name, submit: event => {
      event.preventDefault();
      let change;
      try { change = make(Object.fromEntries(new FormData(node))); } catch (error) { return toast(error.message, { bad: true }); }
      save(node, change);
    } }, el("div", { class: "fields" }, fields), locked ? el("p", { class: "muted" }, locked) : null, free ? el("div", { class: "row" }, el("button", { type: "submit", "aria-label": `Save ${what}` }, "Save"), remove ? button("Remove", async () => {
      if (await confirm("Remove this setting?", "The studio removes it from the file, if unop check accepts the result.", "Remove")) save(node, remove);
    }, { class: "danger", "aria-label": `Remove ${what}` }) : null) : null);
    if (!free) for (const item of node.elements) item.disabled = true;
    return node;
  }
  const number = (text, name) => { if (text.trim() === "" || !(Number(text) >= 0)) throw new Error(`${name} needs a number of 0 or more`); return Number(text); };

  function step_form(node) {
    const { retries, backoff_s, scope, key } = node.settings;
    const set = data => Object.fromEntries(Object.entries({ retries: () => number(data.retries, "Retries"), backoff_s: () => number(data.backoff_s, "Wait"), scope: () => data.scope, key: () => data.key.trim() || null })
      .filter(([name]) => !node.fixed.includes(name)).map(([name, value]) => [name, value()]));
    const made = form("step", [field("Retries", input("retries", retries, { type: "number", min: 0, step: 1 })), field("Wait before a retry (s)", input("backoff_s", backoff_s, { type: "number", min: 0, step: "any" })),
      field("Result", choose("scope", [["run", "for one run"], ["workflow", "shared by all runs"]], scope)), field("Key (optional)", input("key", key))], data => ({ kind: "step", name: node.name, value: set(data) }));
    for (const name of node.fixed) { made.elements[name].disabled = true; made.elements[name].title = "The code computes this value"; }
    return made;
  }
  function route_form(from, row) {
    const table = row?.table ?? {}, sign = ["equals", "in", "gt", "lt"].find(name => name in table) ?? ("exists" in table ? (table.exists ? "exists" : "absent") : "");
    const steps = graph.nodes.filter(node => node.kind === "step").map(node => node.name), later = steps.slice(steps.indexOf(from) + 1);
    return form(row ? `route ${row.source} ${row.index}` : "route new", [field("Field of the output", input("field", table.field, { placeholder: "ticket.severity" })), field("Condition", choose("sign", SIGNS, sign)),
      field("Value", input("value", sign && !["exists", "absent"].includes(sign) ? show(table[sign]) : "", { placeholder: "high, 3, or [\"a\", \"b\"]" })), field("Next step", choose("to", [...later, "end"].map(name => [name, name]), [table.to].flat()[0])),
      field("Also in parallel (optional)", input("more", [table.to].flat().slice(1).join(", "), { placeholder: later.slice(0, 2).join(", ") })), field("Parallel steps: continue after", choose("join", [["all", "all of them"], ["any", "the first that succeeds"]], table.join)),
      field("Parallel steps: then", choose("join_to", [["", "the step after them"], ...[...later, "end"].map(name => [name, name])], table.join_to ?? ""))],
    data => {
      const value = { from };
      if (data.sign) {
        if (!data.field.trim()) throw new Error("A condition needs a field of the output");
        value.field = data.field.trim();
        if (["exists", "absent"].includes(data.sign)) value.exists = data.sign === "exists"; else value[data.sign] = read(data.value);
      }
      const more = data.more.split(",").map(name => name.trim()).filter(Boolean), list = more.length || Array.isArray(table.to);
      return { kind: "routes", source: row?.source, index: row?.index ?? null, value: { ...value, to: list ? [data.to, ...more] : data.to, ...(list && (data.join !== "all" || table.join) ? { join: data.join } : {}), ...(list && data.join_to ? { join_to: data.join_to } : {}) } };
    }, { remove: row && { kind: "routes", source: row.source, index: row.index, value: null }, locked: row?.source === "workspace.toml" ? "This route is in workspace.toml, which several workflows share." : "" });
  }
  function hook_form(node) {
    const row = node && node.index !== null ? graph.hooks.find(item => item.source === node.source && item.index === node.index) : null, table = row?.table ?? {};
    const kind = ["command", "workflow", "prompt"].find(name => name in table) ?? "command";
    if (node && !row) return el("p", { class: "muted" }, `This hook is in ${node.source}. Change it there.`);
    return form(row ? "hook" : "hook new", [field("Event", choose("on", EVENTS.map(name => [name, name]), table.on)), field("Subject (* is any text)", input("match", table.match ?? "*")), field("Action", choose("kind", [["command", "command"], ["workflow", "workflow file"], ["prompt", "question to the model"]], kind)),
      field("Maximum time (s)", input("timeout_s", table.timeout_s ?? 30, { type: "number", min: 1, step: 1 })), field("If the hook fails", choose("on_fail", [["", "default"], ["block", "block"], ["continue", "continue"]], table.on_fail ?? "")),
      field("Command, file, or question", area("action", show(table[kind] ?? "")), true)],
    data => ({ kind: "hooks", source: row?.source, index: row?.index ?? null, value: { on: data.on, match: data.match, [data.kind]: data.kind === "command" ? read(data.action) : data.action,
      ...(Number(data.timeout_s) !== 30 || "timeout_s" in table ? { timeout_s: number(data.timeout_s, "Maximum time") } : {}), ...(data.on_fail ? { on_fail: data.on_fail } : {}) } }),
    { remove: row && { kind: "hooks", source: row.source, index: row.index, value: null } });
  }
  const parent_note = row => row?.source === "workspace.toml" ? el("p", { class: "muted" }, "The value is in workspace.toml. Save puts a value for this workflow only in its own file.") : null;
  function connection_form(name, row) {
    const value = row?.value ?? { methods: ["GET"], paths: [] }, methods = value.methods ?? [];
    return el("details", { "data-setting": `connections ${name}`, open: !row }, el("summary", {}, name ? `${name}: ${value.base_url}` : "New connection"), parent_note(row), form(`connections ${name}`, [
      ...(row ? [] : [field("Name", input("name", ""), true)]), field("Address", input("base_url", value.base_url, { placeholder: "https://api.example.com" }), true), field("Methods", input("methods", methods.join(", "))),
      field("Secret reference", input("secret_ref", value.secret_ref, { placeholder: "env://API_TOKEN" })), field("Paths, one per line", area("paths", (value.paths ?? []).join("\n")), true),
      ...methods.map(method => field(`Gate of ${method}`, choose(`gate ${method}`, [["", "default"], ["allow", "allow"], ["ask", "ask"], ["deny", "deny"]], value.gates?.[method] ?? "")))],
    data => {
      const next = { ...value, base_url: data.base_url.trim(), methods: data.methods.split(",").map(item => item.trim().toUpperCase()).filter(Boolean), paths: data.paths.split("\n").map(item => item.trim()).filter(Boolean) };
      if (data.secret_ref.trim()) next.secret_ref = data.secret_ref.trim(); else delete next.secret_ref;
      const gates = Object.fromEntries(next.methods.map(method => [method, data[`gate ${method}`] ?? value.gates?.[method]]).filter(([, item]) => item));
      if (Object.keys(gates).length) next.gates = gates; else delete next.gates;
      return { kind: "connections", name: name || data.name.trim(), value: next };
    }, { remove: row && row.source !== "workspace.toml" ? { kind: "connections", name, value: null } : null }));
  }
  const var_form = (name, row) => form(`vars ${name}`, [name ? null : field("Name", input("name", "")), field(name || "Value", input("value", row ? show(row.value) : "", typeof row?.value === "number" ? NUMBER : {}), Boolean(name))].filter(Boolean),
    data => ({ kind: "vars", name: name || data.name.trim(), value: read(data.value) }), { remove: row && row.source !== "workspace.toml" ? { kind: "vars", name, value: null } : null });

  function details(id) {
    const node = graph.nodes.find(item => item.id === id), part = (text, ...rest) => el("section", { class: "stack" }, el("h3", {}, text), ...rest);
    if (id === "settings") return ["Settings of the workflow", [
      graph.problems.length ? part("Problems", el("ul", { class: "danger" }, graph.problems.map(text => el("li", {}, text)))) : null, graph.warnings.length ? part("Warnings", el("ul", { class: "warn" }, graph.warnings.map(text => el("li", {}, text)))) : null,
      part("Variables", ...Object.entries(graph.vars).map(([name, row]) => var_form(name, row)), can("edit") ? el("details", {}, el("summary", {}, "New variable"), var_form("", null)) : null),
      part("Connections", ...Object.entries(graph.connections).map(([name, row]) => connection_form(name, row)), can("edit") ? el("details", {}, el("summary", {}, "Add a connection"), connection_form("", null)) : null),
      can("edit") ? part("Hooks", el("details", {}, el("summary", {}, "New hook"), hook_form(null))) : null]];
    if (id.startsWith("undo:")) {
      const undo = graph.undo.find(item => item.name === id.slice(5));
      return [`Undo: ${id.slice(5)}`, undo ? [el("p", {}, `A rollback calls ${undo.in}, line ${undo.line} of ${graph.path}.`), el("ul", { class: "calls" }, undo.requests.map(row => el("li", {}, el("code", {}, `${row.op} ${row.target} `), gate(row.gate))))]
        : [el("p", { class: "danger" }, "No undo handler has this name.")]];
    }
    if (id.startsWith("agent:")) {
      const [, name, index] = id.match(/^agent:(.*):(\d+)$/), agent = graph.nodes.find(item => item.id === `step:${name}`)?.agents[index];
      return [`Agent call in ${name}`, [el("p", { class: "muted" }, `Line ${agent.line} of ${graph.path}. Change it in the file.`), agent.prompt ? el("pre", {}, agent.prompt) : el("p", { class: "muted" }, "The code makes the prompt."), ...agent.tools.map(tool => el("p", { class: "row" }, el("code", {}, tool.tool), gate(tool.gate)))]];
    }
    const routes = name => [...graph.routes.filter(row => row.table.from === name).map(row => route_form(name, row)), ...(can("edit") && !graph.main ? [el("details", {}, el("summary", {}, "New route"), route_form(name, null))] : [])];
    switch (node.kind) {
      case "step": return [`Step: ${node.name}`, [el("p", { class: "muted" }, `${node.function}, line ${node.line} of ${graph.path}`), step_form(node), graph.main ? null : part("Routes after this step", ...routes(node.name))]];
      case "route": return [`Routes after ${node.name}`, [el("p", { class: "muted" }, "The first route that matches selects the next step."), ...routes(node.name)]];
      case "hook": return [`Hook: ${node.on}`, [hook_form(node)]];
      default: return [`Subflow: ${node.name}`, [el("p", {}, `Steps: ${node.steps.join(", ")}`), node.path ? button("Open this workflow", () => open(node.path)) : null]];
    }
  }
  function show_side(text, parts) {
    title.textContent = text;
    body.replaceChildren(...parts.filter(Boolean));
    side.dataset.shows = "";
    side.inert = false;
    side.classList.add("open");
    document.getElementById("studio-side")?.setAttribute("aria-expanded", "true");
    title.focus({ preventScroll: true });
    side.scrollTop = 0;
  }
  function inspect(id, setting) {
    if (!graph) return;
    const from = [...cards].find(([, item]) => item.contains(document.activeElement))?.[0];
    if (from) opener = from;
    cards.get(selected)?.classList.remove("open");
    selected = id;
    const [text, parts] = details(id);
    show_side(text, id === "settings" ? [summary_card(graph.summary), ...parts] : parts);
    cards.get(id)?.classList.add("open");
    draw_code();
    const row = setting && [...body.querySelectorAll("[data-setting]")].find(item => item.dataset.setting === setting);
    if (row) { row.open = true; row.scrollIntoView({ block: "nearest" }); }
    if (cards.has(id)) reveal(id);
  }

  // Dry run.

  const short = value => { const text = show(value); return text.length > 160 ? `${text.slice(0, 160)}…` : text; };
  async function dry_run() {
    if (!graph) return;
    const mine = ++turn;
    run_button.disabled = true;
    say("The dry run is in progress. Nothing is sent.");
    let done;
    try {
      done = await api(`${base}/runs`, { path: graph.path, dry_run: true, fixtures: graph.fixtures });
    } catch (error) {
      return say(el("span", { class: "danger" }, `The dry run did not start: ${error.message}`));
    } finally {
      run_button.disabled = false;
    }
    if (mine !== turn) return;
    if (done.state === "NOT_ACCEPTED") return say(el("span", { class: "warn" }, "A person must accept this version first. In a terminal, in the workspace:"), accept());
    if (!done.steps) return say(el("span", { class: "danger" }, `The dry run did not start: ${done.error ?? done.state}`));
    draw();
    const { order, edges } = taken(graph, done), nodes = new Map(graph.nodes.map(node => [node.id, node]));
    for (const { id, steps } of order) {  // the results are in place before the first movement, so that no card jumps
      const node = nodes.get(id), out = cards.get(id)?.querySelector("pre.result"), names = new Set(steps.map(item => item.step));
      if (out) { out.hidden = false; out.textContent = steps.map(item => node.kind === "subflow" ? `${item.step}: ${short(item.output)}` : item.state === "SUCCEEDED" ? short(item.output) : item.state).join("\n"); }
      for (const row of done.trace.filter(item => names.has(item.step))) {
        const line = [...(cards.get(id)?.querySelectorAll("[data-request]") ?? [])].find(item => !item.querySelector(".would") && matches(item.dataset.request, row.detail));
        if (line && row.status !== "WARNING") line.append(el("span", { class: `pill result would ${{ WOULD_ASK: "warn", BLOCKED: "danger", DENIED: "danger" }[row.status] ?? "ok"}` }, row.status.replace("_", " ")));
      }
    }
    arrange([...cards.keys()].map(id => nodes.get(id) ?? agent_node(id)));
    fit();
    plane.classList.add("running");
    const pause = still() ? 0 : Math.min(420, 5000 / (order.length || 1));
    for (const { id, steps } of order) {
      for (const [from, to] of edges.filter(edge => edge[1] === id || edge[2] === id)) light(from, to);
      const item = cards.get(id);
      item?.classList.add("active");
      if (pause) await wait(pause);
      if (mine !== turn) return;
      item?.classList.remove("active");
      item?.classList.add("ran");
      item?.classList.toggle("failed", steps.at(-1).state !== "SUCCEEDED");
      for (const [key, other] of cards) if (key.startsWith(`agent:${id.slice(5)}:`) && id.startsWith("step:")) { other.classList.add("ran"); light(id, key); }
      for (const row of done.trace.filter(row => steps.some(step => step.step === row.step) && row.detail.startsWith("hook "))) {
        const hook = graph.nodes.find(node => node.kind === "hook" && node.steps.includes(id) && row.detail.startsWith(`hook ${node.source} ${node.on} `));
        if (hook) { cards.get(hook.id).classList.add("ran"); light(hook.id, id); }
      }
    }
    for (const [from, to] of edges.filter(edge => edge[1] === "end" || edge[2] === "end")) light(from, to);
    if (done.state === "SUCCEEDED") cards.get("end")?.classList.add("ran");
    plane.classList.add("complete");
    const warnings = done.trace.filter(row => row.status === "WARNING").length;
    say(el("span", { class: done.state === "SUCCEEDED" ? "ok" : "danger" }, `Dry run: ${done.state}. ${many(order.length, "part")} ran. Nothing was sent.`), done.error ? el("span", { class: "danger" }, done.error) : "", warnings ? el("span", { class: "muted" }, `${many(warnings, "hook")} did not start.`) : "",
      button("Clear", () => { turn++; draw(); counts(); }, { class: "quiet" }));
  }
  const matches = (pattern, detail) => new RegExp(`^${pattern.split("...").map(part => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join(".*")}(?: \\(|:|$)`).test(detail);
  const agent_node = id => { const [, name] = id.match(/^agent:(.*):\d+$/); return { id, kind: "agent", step: `step:${name}` }; };
  function light(from, to) {
    for (const line of plane.querySelectorAll("path[data-edge]")) if (line.dataset.edge === `${from}>${to}`) line.classList.add("taken");
    if (from.startsWith("route:")) {
      cards.get(from)?.classList.add("ran");
      for (const row of cards.get(from)?.querySelectorAll(".choice") ?? []) if (row.dataset.to.split(" ").includes(to.replace(/^step:/, ""))) row.classList.add("taken");
    }
  }

  // Start.

  commands(() => root.hidden || !graph ? [] : [
    ...(can("dry-run") ? [{ label: `Dry run: ${graph.workflow}`, hint: "studio", run: dry_run }] : []), { label: "Settings of the workflow", hint: "studio", run: () => inspect("settings") }, { label: "Fit the graph", hint: "studio 0", run: () => fit() },
    ...graph.nodes.filter(node => node.kind !== "end").map(node => ({ label: `Go to ${KIND[node.kind]}: ${label(node)}`, hint: "studio", run: () => { focus(node.id); inspect(node.id); } })),
    ...[...files.options].filter(item => item.value !== graph.path).map(item => ({ label: `Open in the studio: ${item.text}`, hint: "studio", run: () => open(item.value) }))]);
  const [found] = await Promise.all([list(), styled]);
  if (!found.length) return can("create") ? (say("No workflow found. Start from a template."), show_side("New workflow", [new_form()]))
    : say("No workflow found. Create one in a terminal:", pill("command", "unop init my-workflow"));
  /** The page can ask for one workflow, and for the path of one run on it: root.wanted = {path or workflow, run_id}. */
  async function show_wanted() {
    const { path, workflow, run_id } = root.wanted ?? {}, wanted = found.find(item => item.path === path || item.name === workflow)?.path;
    root.wanted = null;
    if (wanted ? graph?.path !== wanted : !graph) await open(wanted ?? found[0].path);
    if (run_id && wanted) { await trace(run_id); traces.value = run_id; }
    else if (run_id) toast("The studio does not find the workflow of this run.", { bad: true });
  }
  root.addEventListener("unop-open", show_wanted);
  await show_wanted();
}
