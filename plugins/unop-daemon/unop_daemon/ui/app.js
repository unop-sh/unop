// The page of one workspace.
import { $, api, badge, button, can, close_drawer, confirm, copy, draw, el, inspector, json, link, mount, muted, open_drawer, panel_tabs, pill, signed_in, tabs, toast } from "/kit.js";
import { act, draw_needs, palette_items, run_list, run_view, state, undo_words } from "/run.js";
import { starter, starter_button, summary_card } from "/starter.js";
import { sessions_tab } from "/sessions.js";
import { guard_tab } from "/guard.js";
import { audit_view, connections_view, metrics_view, read_metrics, tiles_view } from "/insight.js";

const GATES = { allow: "runs without a question", ask: "asks you first", deny: "is blocked", unknown: "is decided when it runs" };
const MAX_EVENTS = 500;
const ui = await api("/api/ui").catch(() => ({ panels: [] })), { panels, first } = ui;
signed_in(ui);
const spaces = await api("/api/workspaces").catch(() => []);
const asked = new URLSearchParams(location.search).get("workspace");
const space = spaces.find(item => item.name === asked) ?? spaces.find(item => item.default) ?? { name: "default", default: true };
const base = space.default ? "/api" : `/api/workspaces/${encodeURIComponent(space.name)}`;
const several = spaces.length > 1, here = several ? ` in the workspace ${space.name}` : "";
/** A new page load: no data of one workspace can stay on the page of a different one. */
const go = name => location.assign(`/?workspace=${encodeURIComponent(name)}`);
const run_url = (id, action = "") => `${base}/runs/${encodeURIComponent(id)}${action && "/" + action}`;
const title = several ? `${space.name} - unop` : "unop";
let runs = [], approvals = [], workflows = [], halted = false;
let run = null;       // the run in the drawer, with its steps
let shown = { kind: "", id: "" };  // what the drawer shows

const c = {
  path: (item, action) => run_url(item.run_id, action), decide: item => `${base}/approvals/${encodeURIComponent(item.approval_id)}`,
  name: () => "", waiting: item => approvals.some(other => other.run_id === item.run_id), refresh: () => refresh(),
  open: (item, focus) => open_run(item.run_id, item.workflow, focus),
  trace: panels.some(panel => panel.name === "studio") && (item => { close_drawer(); pick("panel-studio"); const root = document.querySelector("#panel-studio"); root.wanted = { workflow: item.workflow, run_id: item.run_id }; root.dispatchEvent(new Event("unop-open")); }),
  started: result => result.run_id ? open_run(result.run_id, "Run") : toast("The workflow is starting. It will show up in the list."),
};

// Drawer.

function left() {
  shown = { kind: "", id: "" };
  run = null;
  history.replaceState(null, "", location.pathname + location.search);
  refresh();
}
async function open_run(id, title, focus) {
  if (shown.id !== id) draw("drawer-body", ["loading", id], () => [muted("Loading")]);
  shown = { kind: "run", id };
  history.replaceState(null, "", "#run/" + encodeURIComponent(id));
  open_drawer(title ?? "Run", left);
  await refresh();
  if (focus) $(focus)?.focus();
}

async function start(target, item, vars) {
  await act(target, () => api(`${base}/runs`, { path: item.path, vars }), c.started, c);
}
function values(text) {
  const lines = text.split("\n").filter(line => line.trim());
  const wrong = lines.find(line => line.indexOf("=") < 1);
  if (wrong) throw new Error(`"${wrong}" needs the form name=value`);
  return Object.fromEntries(lines.map(line => [line.slice(0, line.indexOf("=")).trim(), line.slice(line.indexOf("=") + 1).trim()]));
}

function plan_view(item, plan) {
  const line = (name, row) => el("li", {}, el("code", {}, name), ` ${GATES[row.gate] || row.gate}. `, row.undo ? undo_words(row.undo) : row.irreversible ? "Cannot be undone." : "");
  const part = (title, rows) => rows.length ? [el("h3", {}, title), el("ul", { class: "calls" }, rows)] : [];
  const contents = (plan, where) => [
    ...part(`Steps, in order${where}`, plan.steps.map((step, index) => el("li", {}, `${index + 1}. ${step}`))),
    ...part(`What it contacts${where}`, plan.requests.map(row => line(`${row.op} ${row.target}`, row))),
    ...part(`Questions that it asks you${where}`, (plan.approvals ?? []).map(row => el("li", {}, json(row.reason), row.driver ? ` Driver: ${row.driver}` : ""))),
    ...part(`What its AI can use${where}`, plan.tools.map(row => line(row.tool, row))),
    ...part(`Plugins${where}`, plan.plugins.map(row => el("li", {}, el("code", {}, row.seam), ` ${row.name} `, Object.keys(row.settings).length ? json(row.settings) : ""))),
    ...part(`Hooks${where}`, plan.hooks.map(row => el("li", {}, el("code", {}, row.on), ` runs ${json(row.action)}`))),
    ...Object.entries(plan.subflows).flatMap(([name, inner]) => contents(inner, ` (subflow ${name})`)),
  ];
  return [
    ...part("Problems to fix first", plan.problems.map(text => el("li", { class: "danger" }, text))), summary_card(plan.summary), ...contents(plan, ""),
    !can("run") ? null : el("form", { class: "stack", submit: async event => {
      event.preventDefault();
      try { await start(event.target.querySelector("button"), item, values($("vars").value)); } catch (error) { toast(error.message, { bad: true }); }
    } }, el("label", { for: "vars" }, "Values (optional)"), el("textarea", { id: "vars", rows: 3, spellcheck: "false", "aria-describedby": "vars-help", "data-key": "vars" }),
    el("p", { id: "vars-help", class: "muted" }, "One per line, for example team=ops"), el("button", { type: "submit", class: "primary" }, "Run")),
    el("details", { class: "expert", "data-key": "expert" }, el("summary", { "data-key": "expert" }, "Details for experts"), el("div", { class: "stack" },
      el("div", { class: "row" }, plan.code_digest ? pill("code digest", plan.code_digest) : null, plan.manifest_digest ? pill("manifest digest", plan.manifest_digest) : null,
        pill("command", `unop check ${item.path}`), pill("command", `unop run ${item.path} --json`)),
      el("div", {}, button("Copy JSON", () => copy("JSON", json(plan)), { class: "quiet" })), el("pre", { tabindex: 0, "aria-label": "Raw JSON" }, json(plan)))),
  ];
}
async function open_plan(item) {
  shown = { kind: "plan", id: item.path };
  open_drawer(`Plan: ${item.name}`, left);
  draw("drawer-body", ["reading", item.path], () => [muted("Reading the plan")]);
  let view;
  try {
    const plan = await api(`${base}/workflows/plan?path=${encodeURIComponent(item.path)}`);
    view = () => plan_view(item, plan);
  } catch (error) {
    view = () => [el("p", { class: "danger" }, `The plan is not available: ${error.message}`)];
  }
  if (shown.id === item.path) draw("drawer-body", ["plan", item.path], view);  // a slow answer must not replace a newer view
}

function open_starter() {
  shown = { kind: "new", id: "" };
  open_drawer("New workflow", left);
  draw("drawer-body", ["new"], () => [starter({ api, base, done: async path => {
    workflows = await api(`${base}/workflows`);
    draw_all();
    const item = workflows.find(other => other.path === path);
    if (item) await open_plan(item);
  } })]);
}

// Overview.

function card(item) {
  const last = runs.find(other => other.workflow === item.name);
  return el("article", { class: "card", tabindex: -1, "data-row": true, "data-key": `workflow ${item.path}` }, el("h3", {}, item.name), el("code", { class: "muted" }, item.path),
    item.error ? el("p", { class: "danger" }, `Cannot be read: ${item.error}`) : muted(words(item.steps.length)),
    last ? el("div", { class: "row" }, el("span", { class: "muted" }, "Last run:"), state(last.state)) : item.error ? null : muted("It has not run yet."),
    item.error ? null : el("div", { class: "row" },
      !can("run") ? null : button("Run", event => start(event.currentTarget, item, {}), { class: "primary", disabled: halted, "aria-label": `Run ${item.name}`, "data-key": `start ${item.path}` }),
      button("Check plan", () => open_plan(item), { "aria-label": `Check plan of ${item.name}`, "data-key": `plan ${item.path}` })));
}
const words = count => `${count} step${count === 1 ? "" : "s"}`;
function draw_all() {
  const count = (...states) => runs.filter(item => states.includes(item.state)).length;
  const tiles = [["Wait for you", approvals.length, "warn"], ["Need a check", count("NEEDS_OPERATOR", "ROLLBACK_FAILED"), "danger"], ["Work now", count("RUNNING", "ROLLING_BACK"), "ok"], ["Workflows", workflows.length]];
  draw("tiles", tiles, () => [tiles_view(tiles)]);
  badge("approvals", approvals.length);
  $("halted").hidden = !halted;
  $("rearm").hidden = !halted || !can("rearm");
  $("kill-all").hidden = !can("kill-all");
  draw_needs(approvals, runs, c);
  draw("workflows", [workflows, halted, runs.map(item => [item.workflow, item.state])], () => [el("div", { class: "row" }, workflows.length ? null : muted(can("create") ? "No workflow found. Start from a template." : "No workflow found."), can("create") ? starter_button(open_starter) : null),
    ...(workflows.length ? [el("div", { class: "cards" }, workflows.map(card))] : [])]);
  draw("runs", [runs, shown], () => runs.length ? [run_list(runs, c, item => item.run_id === shown.id)] : [muted(can("run") ? "No runs yet. Choose Run at a workflow." : "No runs yet.")]);
  document.title = approvals.length ? `(${approvals.length}) ${title}` : title;
}

// Refresh and live events.

let reading = null, again = false;
async function read() {
  const { kind, id } = shown;
  let detail = null;
  [runs, approvals, { halted }, detail] = await Promise.all([api(`${base}/runs?limit=50`), api(`${base}/approvals`), api(`${base}/status`),
    kind === "run" ? api(run_url(id)).catch(() => null) : null]);
  draw_all();
  if (kind !== "run" || id !== shown.id) return;  // a click during the read starts one more read
  run = detail;
  if (run) $("drawer-title").textContent = run.workflow;
  draw("drawer-body", run ?? id, () => run ? run_view(run, c) : [muted("This run is not available.")]);
}
/** One read at a time. A request during a read causes one more read. */
function refresh() {
  again = true;
  return reading ??= (async () => {
    while (again) {
      again = false;
      try { await read(); } catch (error) { if ($("lost").hidden) toast(`Cannot read the runs: ${error.message}`, { bad: true }); }
    }
    reading = null;
  })();
}

const events = [];
const live = inspector("live", () => events);
let timer;
function connect() {
  const source = new EventSource(`${base}/events`);  // new events only: onopen reads the current state
  source.onopen = () => { link(true); refresh(); };
  const news = event => {
    if (event.type === "journal") {
      try { events.unshift(JSON.parse(event.data)); } catch { return; }
      events.length = Math.min(events.length, MAX_EVENTS);
      if (!$("activity").hidden) live.show();
    }
    timer ??= setTimeout(() => { timer = null; refresh(); }, 200);
  };
  source.addEventListener("journal", news);
  source.addEventListener("status", news);
  source.onerror = () => {
    source.close();
    link(false);
    api(`${base}/runs?limit=1`).catch(() => {});  // EventSource hides a 401; this request goes to the login page
    setTimeout(connect, 3000);
  };
}

async function kill_all(target) {
  if (await confirm(`Stop everything${here}?`, "Every run stops, and no new run can start until you choose Allow runs again.\nChanges that are already made will stay. You can undo them run by run.", "Stop everything"))
    await act(target, () => api(`${base}/kill-all`, {}), `Everything${here} is stopped. New runs are blocked.`, c);
}
async function kill_spaces() {
  if (await confirm("Stop everything in all workspaces?", "Every run stops, and no new run can start until each workspace permits runs again.\nChanges that are already made will stay.", "Stop everything"))
    await act(null, () => api("/api/workspaces/kill-all", {}), result => toast(result.workspaces.map(item => `${item.workspace}: ${item.stopped ? "stopped" : "NOT STOPPED"}`).join("\n"),
      { bad: result.workspaces.some(item => !item.stopped) }), c);
}
const rearm = target => act(target, () => api(`${base}/rearm`, {}), "New runs can start again. Nothing was started.", c);

mount(() => [
  ...workflows.filter(item => !item.error).flatMap(item => [{ label: `Check plan: ${item.name}`, hint: item.path, run: () => open_plan(item) },
    ...(can("run") ? [{ label: `Run: ${item.name}`, hint: item.path, run: () => start(null, item, {}) }] : [])]),
  ...palette_items(runs, approvals, run, c),
  ...(can("create") ? [{ label: "New workflow from a template", hint: "create", run: open_starter }] : []),
  ...(can("kill-all") ? [{ label: `Stop everything${here} (kill-all)`, hint: "all runs", run: () => kill_all(null) }] : []),
  ...(several && can("kill-all") ? [{ label: "Stop everything in all workspaces", hint: "this server", run: kill_spaces }] : []),
  ...spaces.filter(item => item !== space).map(item => ({ label: `Open workspace: ${item.name}`, hint: item.halted ? "stopped" : "workspace", run: () => go(item.name) })),
  ...(halted && can("rearm") ? [{ label: "Allow runs again (rearm)", hint: "all runs", run: () => rearm(null) }] : []),
  ...[...document.querySelectorAll("#nav [role=tab]")].map(tab => ({ label: `Go to: ${tab.textContent.replace(/\d+\+?$/, "")}`, hint: "view", run: () => tab.click() })),
  { label: "Close the details", hint: "Esc", run: close_drawer },
]);
$("kill-all").addEventListener("click", event => kill_all(event.currentTarget));
$("rearm").addEventListener("click", event => rearm(event.currentTarget));
$("events").append(live.node);
$("workspace-label").hidden = !several;
$("workspace").append(...spaces.map(item => el("option", { value: item.name, selected: item === space }, item.name)));
$("workspace").addEventListener("change", event => go(event.target.value));
/** A view that reads its data each time that it opens. */
const reads = (id, load, view) => async () => {
  try { const data = await load(); draw(id, data, () => view(data)); } catch (error) { draw(id, error.message, () => [el("p", { class: "danger" }, `This is not available: ${error.message}`)]); }
};
const show_metrics = reads("numbers", read_metrics, data => metrics_view(data, [["Remote sessions now", data.find(item => item.name === "unop_active_remote_sessions")?.value ?? 0]], labels => !labels.workspace || labels.workspace === space.name));
const pick = tabs([{ id: "overview", label: "Overview", icon: "home" },
  { id: "runs", label: "Runs", icon: "runs", group: "Operate", of: "overview" }, { id: "activity", label: "Live trail", icon: "live", group: "Operate", open: live.show }, { id: "approvals", label: "Approvals", icon: "approve", group: "Operate", of: "overview" },
  { id: "workflows", label: "Workflows", icon: "flow", group: "Build", of: "overview" }, ...panel_tabs(panels, base).map(tab => ({ ...tab, open: () => {
    if (shown.kind === "plan") close_drawer();  // a panel can change the workflow, and the plan would then be the old one
    return tab.open();
  } })), { id: "connections", label: "Connections and packs", icon: "link", group: "Build", open: reads("connections-list", () => api(`${base}/connections`), connections_view) },
  guard_tab(base, () => { if (shown.kind === "plan") close_drawer(); }), ...sessions_tab(ui),
  { id: "metrics", label: "Metrics", icon: "chart", group: "Observe", open: show_metrics }, { id: "audit", label: "Audit", icon: "list", group: "Observe", open: reads("decisions", () => api(`${base}/audit`), rows => audit_view(rows, c.open)) }]);
setInterval(() => { if (!$("metrics").hidden && !document.hidden) show_metrics(); }, 5000);
if (first && !location.hash) pick(`panel-${first}`);
connect();
const linked = location.hash.match(/^#run\/(.+)$/);
if (linked) open_run(decodeURIComponent(linked[1]));
workflows = await api(`${base}/workflows`).catch(error => { toast(`Cannot read the workflows: ${error.message}`, { bad: true }); return []; });
await refresh();
draw_all();
