// The page of all servers. A server that does not answer keeps its last data, with a mark.
import { $, api, badge, button, can, close_drawer, confirm, copy, draw, el, link, mount, muted, open_drawer, panel_tabs, pill, signed_in, tabs, toast, when } from "/kit.js";
import { act, draw_needs, palette_items, run_list, run_view } from "/run.js";
import { sessions_tab } from "/sessions.js";
import { audit_view, connections_view, metrics_view, read_metrics } from "/insight.js";
import { fleet } from "./fleet.js";

const node_url = (node, ...parts) => "/api/nodes/" + [node, ...parts].map(encodeURIComponent).join("/");
const at = (item, ...parts) => node_url(item.node, "workspaces", item.workspace, ...parts);
const spaces_of = name => nodes.find(node => node.name === name)?.workspaces ?? [];
/** The server, and its workspace if it has more than one. */
const place = item => spaces_of(item.node).length > 1 ? `${item.node}/${item.workspace}` : item.node;
const ui = await api("/api/ui").catch(() => ({ panels: [], sql: false }));
signed_in(ui);
const studio = ui.panels.find(panel => panel.name === "studio");
let nodes = [], runs = [], approvals = [], run = null, sql_on = false;
let shown = { kind: "", id: "", node: "", workspace: "" };  // what the drawer shows

const c = {
  remote: true, path: (item, action) => at(item, "runs", item.run_id, ...(action ? [action] : [])), decide: item => at(item, "approvals", item.approval_id),
  name: item => `${place(item)}: `, waiting: item => approvals.some(other => other.node === item.node && other.workspace === item.workspace && other.run_id === item.run_id), refresh: () => refresh(),
  open: (item, focus) => open_run(item, focus),
  trace: studio && (item => open_studio(item, { workflow: item.workflow, run_id: item.run_id })),
  started: (result, from) => result.run_id ? open_run({ node: from.node, workspace: from.workspace, run_id: result.run_id, workflow: "Run" }) : toast("The workflow is starting. It will show up in the list."),
};

// Drawer.

function left() {
  shown = { kind: "", id: "", node: "", workspace: "" };
  run = null;
  refresh();
}
const is_shown = item => item.run_id === shown.id && item.node === shown.node && item.workspace === shown.workspace;
async function open_run(item, focus) {
  if (!is_shown(item)) draw("drawer-body", ["loading", item.node, item.run_id], () => [muted("Loading")]);
  shown = { kind: "run", id: item.run_id, node: item.node, workspace: item.workspace };
  open_drawer(`${place(item)}: ${item.workflow}`, left);
  await refresh();
  if (focus) $(focus)?.focus();
}

async function start(target, where, item) {
  if (await confirm(`Run ${item.name} on ${place(where)}?`, "The rules and approvals of that server apply.", "Run", { tone: "primary" }))
    await act(target, () => api(at(where, "runs"), { path: item.path, vars: {} }), result => c.started(result, where), c);
}
/** The studio with the files of a server below this hub. It is to read only: a change needs the page of that server. */
async function open_studio(where, wanted) {
  close_drawer();
  pick("studio");
  const root = $("studio"), base = at(where).replace(/\/$/, "");
  root.replaceChildren(muted(`Reads the workflow from ${place(where)}`));
  try {
    const module = await import("/ui/plugins/studio/panel.js"), box = el("div", { class: "stack" });
    root.replaceChildren(el("p", { class: "muted" }, `${place(where)}. To change this workflow, use the page of that server.`), box);
    box.wanted = wanted;
    await module.default(box, { api, base, el, button, pill, toast, confirm, commands: () => {}, actions: studio.actions.filter(name => ["approve", "dry-run"].includes(name)) });
  } catch (error) { root.replaceChildren(el("p", { class: "danger" }, `The studio did not start: ${error.message}`)); }
}
/** A part of the drawer that reads its data when it opens. */
function later(title, load) {
  const box = el("div", { class: "stack" }), node = el("details", { "data-key": title, toggle: async () => {
    if (!node.open || box.firstChild) return;
    box.replaceChildren(muted("Loading"));
    try { box.replaceChildren(...await load()); } catch (error) { box.replaceChildren(el("p", { class: "danger" }, `This is not available: ${error.message}`)); }
  } }, el("summary", { "data-key": `open ${title}` }, title), box);
  return node;
}
async function open_node(node) {
  shown = { kind: "node", id: node.name, node: node.name };
  open_drawer(node.name, left);
  draw("drawer-body", ["node", node.name], () => [muted("Reading the workflows")]);
  const lists = await Promise.all(node.workspaces.map(space => workflows({ node: node.name, workspace: space.name })));
  if (shown.kind === "node" && shown.id === node.name) draw("drawer-body", ["node", node.name, "read"], () => [
    ...node_facts(node), node.kind === "hub" ? el("div", {}, button("Show its servers", () => { close_drawer(); pick("fleet"); view.show(node.name); })) : null, ...lists.flat(),
    ...(runs.some(item => item.node === node.name) ? [el("h3", {}, "Runs"), run_list(runs.filter(item => item.node === node.name).slice(0, 20), c, is_shown)] : []),
    ...node.workspaces.flatMap(space => {
      const where = { node: node.name, workspace: space.name }, name = node.workspaces.length > 1 ? ` of ${space.name}` : "";
      return [later(`Connections and packs${name}`, async () => connections_view(await api(at(where, "connections")))), later(`Audit${name}`, async () => audit_view(await api(at(where, "audit")), row => open_run({ ...where, ...row })))];
    }),
    el("div", { class: "row" }, pill("server", node.name), node.url ? pill("address", node.url) : null)]);
}
async function workflows(where) {
  const title = el("h3", {}, spaces_of(where.node).length > 1 ? `Workflows of ${where.workspace}` : "Workflows");
  try {
    const found = await api(at(where, "workflows"));
    return [title, found.length ? el("ul", { class: "stack" }, found.map(item => el("li", { class: "row spread" }, el("span", {}, `${item.name} `, el("code", { class: "muted" }, item.path)),
      item.error ? el("span", { class: "danger" }, "Cannot be read") : el("span", { class: "row" }, studio ? button("Graph", () => open_studio(where, { path: item.path }), { class: "quiet", "aria-label": `Graph of ${item.name}`, "data-key": `graph ${where.workspace} ${item.path}` }) : null, !can("run") ? null : button("Run", event => start(event.currentTarget, where, item), { "aria-label": `Run ${item.name}`, "data-key": `start ${where.workspace} ${item.path}` })))))
      : muted("No workflow found.")];
  } catch (error) {
    return [title, el("p", { class: "danger" }, `The workflows are not available: ${error.message}`)];
  }
}

const table = rows => el("div", { class: "scroll" }, el("table", {}, el("thead", {}, el("tr", {}, Object.keys(rows[0]).map(name => el("th", { scope: "col" }, name)))),
  el("tbody", {}, rows.map(row => el("tr", {}, Object.values(row).map(value => el("td", {}, value === null ? "-" : typeof value === "object" ? JSON.stringify(value) : value)))))));

function open_sql() {
  shown = { kind: "sql", id: "sql", node: "", workspace: "" };
  open_drawer("Read-only SQL", left);
  draw("drawer-body", ["sql", sql_on], () => {
    const result = el("div", { class: "stack", role: "status" });
    if (!sql_on) return [el("p", {}, "SQL from this page is off. The operator permits it for one journal of this computer: set sql_root in ~/.config/unop/hub.toml."),
      muted("In a terminal, it is always available:"), pill("command", 'unop-hub sql "SELECT state, count(*) AS runs FROM runs GROUP BY state" --root WORKSPACE')];
    return [muted("One SELECT on the journal that sql_root names. It cannot change data. Maximum: 1000 rows and 5 seconds."),
      el("form", { class: "stack", submit: async event => {
        event.preventDefault();
        const target = event.target.querySelector("button");
        target.disabled = true;
        try {
          const { rows } = await api("/api/sql", { statement: $("statement").value });
          result.replaceChildren(muted(`${rows.length} row${rows.length === 1 ? "" : "s"}`), ...(rows.length ? [table(rows), el("div", {}, button("Copy as JSONL", () => copy("rows", rows.map(row => JSON.stringify(row)).join("\n"))))] : []));
        } catch (error) { result.replaceChildren(el("p", { class: "danger" }, error.message)); }
        target.disabled = false;
      } }, el("label", { for: "statement" }, "Statement"), Object.assign(el("textarea", { id: "statement", rows: 4, spellcheck: "false", "data-key": "statement" }),
        { value: "SELECT state, count(*) AS runs FROM runs GROUP BY state" }), el("button", { type: "submit", class: "primary" }, "Read")), result];
  });
}

// Overview.

const node_facts = node => [
  muted(node.kind === "hub" ? `A hub: ${node.url ?? "it is below a different hub"}` : node.mode === "outbound" ? "This server calls the hub" : node.url ?? `Below the hub ${node.hub}`), node.error ? el("p", { class: "danger" }, node.error) : null,
  node.queued ? el("p", {}, `Actions that wait for this server: ${node.queued}.`) : null,
  node.expired ? el("p", { class: "danger" }, `Expired actions: ${node.expired}. The server never got them.`) : null,
  ...node.workspaces.filter(space => space.halted).map(space => el("p", { class: "danger" }, `${node.workspaces.length > 1 ? `${space.name}: stopped` : "Stopped"}. New runs are blocked.`)),
  node.workspaces.length > 1 ? el("p", {}, `Workspaces: ${node.workspaces.map(space => space.name).join(", ")}`) : null,
  node.reachable ? null : muted(node.last_answer ? `Last answer ${when(node.last_answer)}. Its runs can be out of date.` : "It has not answered yet."),
];
const rearm = (target, where) => act(target, () => api(at(where, "rearm"), {}), `New runs can start again on ${place(where)}. Nothing was started.`, c);
const all_spaces = () => nodes.flatMap(node => node.workspaces.map(space => ({ node: node.name, workspace: space.name, halted: space.halted, only: node.workspaces.length === 1 })));
async function kill_space(where) {
  if (await confirm(`Stop everything on ${place(where)}?`, "Every run of this workspace stops, and no new run can start until it permits runs again.\nChanges that are already made will stay. Other workspaces continue.", "Stop everything"))
    await act(null, () => api(at(where, "kill-all"), {}), `${place(where)} is stopped. New runs are blocked.`, c);
}
const node_card = node => el("article", { class: "card", tabindex: -1, "data-row": true, "data-key": `server ${node.name}` }, el("div", { class: "row spread" }, el("h3", {}, node.name),
  el("span", { class: `row ${node.reachable ? "ok" : "danger"}` }, el("span", { class: "dot" }), node.reachable ? "Answers" : "Does not answer")),
...node_facts(node), el("div", { class: "row" }, button(node.kind === "hub" ? "Details" : "Workflows", () => open_node(node), { "aria-label": `Workflows of ${node.name}`, "data-key": `node ${node.name}` }),
  ...node.workspaces.filter(space => space.halted && can("rearm")).map(space => button(node.workspaces.length > 1 ? `Allow runs again: ${space.name}` : "Allow runs again", event => rearm(event.currentTarget, { node: node.name, workspace: space.name }), { "data-key": `rearm ${node.name} ${space.name}` }))));

function draw_health() {
  const servers = nodes.filter(node => node.kind !== "hub"), hubs = nodes.length - servers.length;
  const sum = key => servers.reduce((total, node) => total + (node[key] ?? 0), 0), online = servers.filter(node => node.reachable).length;
  const facts = [["Online", online, "ok"], ["Offline", servers.length - online, "danger"], ["Stopped", servers.filter(node => node.halted).length, "danger"],
    ["Actions queued", sum("queued"), "warn"], ["Actions expired", sum("expired"), "danger"], ["Outbound servers", servers.filter(node => node.mode === "outbound").length, ""], ...(hubs ? [["Hubs below", hubs, ""]] : [])];
  draw("health", facts, () => facts.map(([name, count, tone]) => el("span", { class: `row ${count ? tone : "muted"}` }, el("strong", {}, count), name)));
}
/** A choice stays, also when its workspace is not in the answer now. */
function draw_filter() {
  const select = $("workspace"), chosen = select.value;
  const names = [...new Set([...all_spaces().map(item => item.workspace), ...(chosen ? [chosen] : [])])].sort();
  $("workspace-label").hidden = names.length < 2;
  if (names.join() === [...select.options].slice(1).map(option => option.value).join()) return;
  select.replaceChildren(el("option", { value: "" }, "All"), ...names.map(name => el("option", { value: name }, name)));
  select.value = chosen;
}
function draw_all() {
  const words = $("runs-filter").value.toLowerCase().split(/\s+/).filter(Boolean);
  const wanted = $("workspace").value;
  const visible_runs = runs.filter(item => (!wanted || item.workspace === wanted) && words.every(word => `${item.node} ${item.workspace} ${item.workflow} ${item.state} ${item.run_id}`.toLowerCase().includes(word)));
  draw_health();
  draw_filter();
  draw_needs(approvals, runs, c);
  view.draw(nodes, runs, approvals);
  badge("approvals", approvals.length);
  draw("runs", [visible_runs.slice(0, 100), shown], ([some]) => some.length ? [run_list(some, c, is_shown),
    visible_runs.length > some.length ? muted(`${visible_runs.length - some.length} more. Use the filter.`) : null] : [muted(runs.length ? "No run matches." : "No runs yet.")]);
  document.title = approvals.length ? `(${approvals.length}) unop servers` : "unop servers";
}

async function read() {
  [nodes, runs, approvals] = await Promise.all(["nodes", "runs", "approvals"].map(name => api(`/api/${name}`)));
  draw_all();
  if (shown.kind !== "run") return;
  const wanted = shown;
  try {
    const found = await api(at(wanted, "runs", wanted.id));
    if (wanted !== shown) return;
    run = found;
    $("drawer-title").textContent = `${place(run)}: ${run.workflow}`;
    draw("drawer-body", run, () => run_view(run, c));
  } catch (error) {
    if (wanted === shown) draw("drawer-body", error.message, () => [el("p", { class: "danger" }, `This run is not available: ${error.message}`)]);
  }
}
async function refresh() {
  try {
    await read();
    link(true);
  } catch { link(false); }
}

async function ask(event) {
  event.preventDefault();
  const filters = new URLSearchParams([...new FormData(event.target)].filter(([, value]) => value));
  try {
    const answer = await api(`/api/query?${filters}`), rows = answer.rows.map(({ duration_s: times, duration_ms: span, input_tokens, output_tokens, models, ...row }) => ({ ...row,
      "average s": times ? times.average : span.average && span.average / 1000, "maximum s": times ? times.maximum : span.maximum && span.maximum / 1000,
      "tokens in": input_tokens, "tokens out": output_tokens, models: models.join(", ") }));
    const missing = answer.nodes.filter(node => !node.complete);
    $("answer").replaceChildren(rows.length ? table(rows) : muted("No run matches."), ...missing.map(node => el("p", { class: "warn" }, `${node.node}: not complete. ${node.error ?? "It has more runs than one answer can have."}`)),
      el("div", { class: "row" }, pill("command", ["unop-hub query", ...[...filters].map(([name, value]) => name === "duration" ? "--duration" : `--${name.replace("_", "-")} '${value.replaceAll("'", `'\\''`)}'`)].join(" "))));
  } catch (error) { $("answer").replaceChildren(el("p", { class: "danger" }, error.message)); }
}

async function kill_all(target) {
  if (!await confirm("Stop everything on all servers?", "Every run stops, and no new run can start until each server permits runs again.\nChanges that are already made will stay.", "Stop everything")) return;
  await act(target, () => api("/api/kill-all", {}), result => toast((result.all_stopped ? "All servers stopped.\n" : "NOT all servers confirmed the stop.\n")
    + result.nodes.map(item => `${item.node}: ${item.stopped ? "stopped" : item.stopped === null ? "NOT KNOWN" : "NOT STOPPED"}. ${item.detail}`).join("\n"), { bad: !result.all_stopped }), c);
}

const view = fleet({ card: node_card, open: open_node });
mount(() => [
  ...nodes.flatMap(node => [{ label: `Open server: ${node.name}`, hint: node.reachable ? "answers" : "does not answer", run: () => open_node(node) }]),
  ...all_spaces().filter(item => item.halted && can("rearm")).map(item => ({ label: `Allow runs again (rearm): ${place(item)}`, hint: "workspace", run: () => rearm(null, item) })),
  ...all_spaces().filter(item => !item.only && can("kill-all")).map(item => ({ label: `Stop everything on ${place(item)}`, hint: "workspace", run: () => kill_space(item) })),
  ...[...$("workspace").options].slice(1).map(option => ({ label: `Show workspace: ${option.value}`, hint: "filter", run: () => { $("workspace").value = option.value; pick("overview"); draw_all(); } })),
  ...palette_items(runs.slice(0, 100), approvals, run, c),
  { label: "Count runs on all servers", hint: "query", run: () => { pick("query"); $("query-title").focus(); } },
  { label: "Open SQL", hint: "read-only", run: open_sql },
  ...(can("kill-all") ? [{ label: "Stop everything on all servers (kill-all)", hint: "all runs", run: () => kill_all(null) }] : []),
  ...[...document.querySelectorAll("#nav [role=tab]")].map(tab => ({ label: `Go to: ${tab.textContent.replace(/\d+\+?$/, "")}`, hint: "view", run: () => tab.click() })),
  { label: "Close the details", hint: "Esc", run: close_drawer },
]);
$("kill-all").addEventListener("click", event => kill_all(event.currentTarget));
$("sql").addEventListener("click", open_sql);
$("ask").addEventListener("submit", ask);
$("runs-filter").addEventListener("input", draw_all);
$("workspace").addEventListener("change", draw_all);
sql_on = ui.sql;
$("kill-all").hidden = !can("kill-all");
async function show_metrics() {
  try {
    const all = await read_metrics(), one = name => all.filter(item => item.name === name).reduce((sum, item) => sum + item.value, 0);
    draw("numbers", all, () => metrics_view(all, [["Servers that answer", `${one("unop_hub_nodes_online")} of ${one("unop_hub_nodes")}`], ["Client connections", `${one("unop_hub_client_slots_used")} of ${one("unop_hub_client_slots_limit")}`],
      ["Refused: all places used", one("unop_hub_client_refused_total"), "warn"], ["Connections of outbound servers", one("unop_hub_outbound_slots_used")]]));
  } catch (error) { draw("numbers", error.message, () => [el("p", { class: "danger" }, `This is not available: ${error.message}`)]); }
}
const pick = tabs([{ id: "overview", label: "Overview", icon: "home" }, { id: "runs", label: "Runs", icon: "runs", group: "Operate", of: "overview" }, { id: "approvals", label: "Approvals", icon: "approve", group: "Operate", of: "overview" },
  { id: "fleet", label: "Servers", icon: "fleet", group: "Fleet", of: "overview", open: () => nodes.length && view.draw(nodes, runs, approvals) }, ...sessions_tab(ui),
  ...(studio ? [{ id: "studio", label: studio.title, icon: "studio", group: "Build" }] : []), ...panel_tabs(ui.panels.filter(panel => panel !== studio)),
  { id: "metrics", label: "Metrics", icon: "chart", group: "Observe", open: show_metrics }, { id: "query", label: "Query", icon: "search", group: "Observe" }]);
$("studio")?.append(muted("Open a server, then choose Graph at a workflow."), button("Show the servers", () => pick("fleet")));
setInterval(() => { if (!$("metrics").hidden && !document.hidden) show_metrics(); }, 5000);
await refresh();
$("ask").elements.node.append(...nodes.map(node => el("option", { value: node.name }, node.name)));
for (;;) {
  await new Promise(resolve => setTimeout(resolve, 3000));
  await refresh();
}
