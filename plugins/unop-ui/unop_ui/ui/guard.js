// The view "Plugins & Guardrails" of the daemon page and the studio page: what a workflow can load, and a switch for its two files.
// The server decides again for each change. It never changes the policy of the operator or workspace.toml.
import { $, api, button, can, draw, el, icon, muted, toast } from "/kit.js";

const FILE = { workspace: "config.toml", workflow: "workflow.py" }, WHO = { operator: "operator", parent: "workspace.toml", workspace: "config.toml", workflow: "workflow.py" };
const KINDS = { connection: "Connections", runner: "Model runners", session: "Sessions", tools: "Tools", secret: "Secrets", trigger: "Triggers", events: "Events", approval: "Approvals", executor: "Isolation", storage: "Storage",
  archive: "Archives", compress: "Compression", folder: "Agent folders", pack: "Packs of plugins", oauth_presets: "Sign-in presets" };
const words = (...parts) => el("span", { class: "tag" }, ...parts);
let base = "/api", changed = () => {}, state = null, path = "", query = "", show = "all", busy = false;
const folded = new Map();  // the groups that a person opened or closed

async function change(body, done) {
  if (busy) return;
  busy = true;
  $("guard-list").setAttribute("aria-busy", "true");  // the check of the new text takes a moment
  try {
    const answer = await api(`${base}/plugins/toggle`, { path: state.path, ...body });
    toast(`${done}. ${answer.message}.`);
    if (answer.problems.length) toast(`This workflow cannot run now:\n${answer.problems.join("\n")}`, { bad: true });
    changed();
  } catch (error) { toast(`Nothing changed: ${error.message}`, { bad: true }); }
  await read();
  busy = false;
  $("guard-list").removeAttribute("aria-busy");
}

/** One switch. A locked switch keeps the focus, so that the reason is available without a mouse. */
function toggle(row, scope) {
  const { enabled, fixed } = row.scopes[scope], file = FILE[scope];
  const locked = row.locked_by ? `Locked by ${WHO[row.locked_by]}. A workflow cannot change this` : fixed ? `${file}: ${fixed}. Change this rule in the file` : null;
  const on = enabled && !row.locked_by;
  if (!can("plugins")) return el("span", { class: "muted" }, `${file}: ${on ? "on" : "off"}`);
  return el("button", { type: "button", role: "switch", class: "switch", "aria-checked": String(on), "aria-disabled": locked ? "true" : null, "aria-label": `${row.id} in ${file}`, title: locked ?? `Switch ${row.id} ${enabled ? "off" : "on"} in ${file}`,
    "data-key": `switch ${row.id} ${scope}`, click: () => locked ? toast(locked) : change({ scope, plugin: row.id, enabled: !enabled }, `${row.id} is ${enabled ? "off" : "on"}`) }, el("i", {}), file);
}

const line = row => el("li", { class: "plugin" }, el("div", {},
  el("div", { class: "row" }, el("code", {}, row.name), row.used ? words("used here") : null,
    row.locked_by ? el("span", { class: "tag warn", title: row.reason }, icon("lock"), `Locked by ${WHO[row.locked_by]}`) : !row.enabled ? el("span", { class: "tag danger", title: row.reason }, row.disabled_by ? `Off in ${WHO[row.disabled_by]}` : "Cannot load") : null,
    row.overridden ? el("span", { class: "tag", title: `The operator selected ${row.entrypoint} of ${row.candidates.join(", ")}` }, "Overridden") : null),
  row.overridden || row.candidates.length > 1 ? el("p", { class: "muted" }, row.overridden ? `Uses ${row.entrypoint}. Installed: ${row.candidates.join(", ")}` : row.reason) : null),
row.governed ? el("div", { class: "row" }, toggle(row, "workspace"), toggle(row, "workflow")) : el("span", { class: "muted" }, "Part of the server"));

function group(kind, rows) {
  const off = rows.filter(row => !row.enabled).length, node = el("details", { class: "card", "data-key": `group ${kind} ${show} ${query}` },
    el("summary", {}, el("strong", {}, KINDS[kind] ?? `Server: ${kind}`), ` ${rows.length} installed${off ? `, ${off} off` : ""}`), el("ul", { class: "plugins" }, rows.map(line)));
  node.open = Boolean(query) || show !== "all" || (folded.get(kind) ?? (rows.some(row => row.used) || ["connection", "runner"].includes(kind)));
  node.querySelector("summary").addEventListener("click", () => folded.set(kind, !node.open));
  return node;
}

function packs({ packs: attached, available_packs: files }) {
  const free = files.filter(ref => !attached.some(item => item.ref === ref)), admin = can("plugins");
  const file = el("select", { "aria-label": "Pack file to attach", "data-key": "pack file" }, free.map(ref => el("option", { value: ref }, ref)));
  const scope = el("select", { "aria-label": "File that names the pack", "data-key": "pack scope" }, Object.entries(FILE).map(([value, name]) => el("option", { value }, `in ${name}`)));
  return el("section", { class: "card", "aria-label": "Connection packs" }, el("h3", {}, "Connection packs"),
    attached.length ? el("ul", { class: "stack" }, attached.map(item => el("li", { class: "row spread" }, el("span", { class: "row" }, el("code", {}, item.ref), words(WHO[item.scope])),
      admin && item.local && FILE[item.scope] ? button("Detach", () => change({ scope: item.scope, pack: item.ref, enabled: false }, `${item.ref} is detached`), { class: "quiet", "aria-label": `Detach ${item.ref} from ${FILE[item.scope]}`, "data-key": `detach ${item.scope} ${item.ref}` }) : null)))
      : muted("No pack is attached."),
    admin && free.length ? el("div", { class: "row" }, file, scope, button("Attach", () => change({ scope: scope.value, pack: file.value, enabled: true }, `${file.value} is attached`), { "data-key": "attach" })) : null);
}

function rules({ webhook, operator }) {
  const fact = (name, value, tone) => [el("dt", {}, name), el("dd", {}, el("span", { class: `dot ${tone ?? "muted"}` }), " ", value)];
  return [el("section", { class: "card", "aria-label": "Webhook" }, el("h3", {}, "Webhook"), webhook ? el("dl", { class: "summary" }, fact("State", webhook.enabled ? "On" : "Off", webhook.enabled ? "ok" : null),
    [el("dt", {}, "Name"), el("dd", {}, webhook.name)], webhook.secret_ref ? [el("dt", {}, "Secret"), el("dd", {}, words(icon("key"), webhook.secret_ref))] : null) : muted("This workflow has no webhook.")),
  el("section", { class: "card", "aria-label": "Rules of the operator" }, el("h3", { class: "row" }, icon("lock"), "Rules of the operator"), el("dl", { class: "summary" },
    fact("Proxy", operator.proxy ?? "None", operator.proxy ? "ok" : null), fact("Strict outputs", operator.require_strict_outputs ? "Necessary" : "Not necessary", operator.require_strict_outputs ? "ok" : null),
    fact("Isolation", operator.isolated ? "Each run" : "Only with --isolate", operator.isolated ? "ok" : null)), muted("Only the operator can change these, on the server."))];
}

function view(data) {
  const wanted = query.toLowerCase().split(/\s+/).filter(Boolean), groups = new Map(Object.keys(KINDS).map(kind => [kind, []]));
  for (const row of data.plugins) {
    if (!wanted.every(word => `${row.id} ${KINDS[row.kind] ?? row.kind}`.toLowerCase().includes(word)) || show === "off" && row.enabled || show === "used" && !row.used) continue;
    groups.has(row.kind) ? groups.get(row.kind).push(row) : groups.set(row.kind, [row]);
  }
  const found = [...groups].filter(([, rows]) => rows.length);
  return [data.problem ? el("p", { class: "danger" }, `This workflow does not load: ${data.problem}`) : null, el("div", { class: "cards" }, packs(data.guardrails), rules(data.guardrails)),
    el("p", { class: "muted", role: "status" }, `${found.reduce((sum, [, rows]) => sum + rows.length, 0)} of ${data.plugins.length} plugins`),
    ...(found.length ? found.map(([kind, rows]) => group(kind, rows)) : [muted("No plugin matches.")])];
}
const paint = () => state && draw("guard-list", [state, query, show, can("plugins")], () => view(state));

async function read() {
  const asked = path;
  try {
    const found = await api(`${base}/plugins?path=${encodeURIComponent(asked)}`);
    if (asked === path) { state = found; paint(); }
  } catch (error) {
    if (asked !== path) return;
    state = null;
    draw("guard-list", error.message, () => [el("p", { class: "danger" }, `This is not available: ${error.message}`)]);
  }
}

async function open() {
  const root = $("plugins"), select = el("select", { change: event => { path = event.target.value; read(); } });
  if (!$("guard-list")) root.append(el("section", { "aria-labelledby": "plugins-title" }, el("h2", { id: "plugins-title", tabindex: -1 }, "Plugins & Guardrails"),
    muted("A workflow can switch a plugin off. It cannot switch on a plugin that the operator or workspace.toml switched off."),
    el("div", { class: "filters" }, el("label", {}, "Workflow", select), el("label", {}, "Search", el("input", { type: "search", placeholder: "Name or kind", input: event => { query = event.target.value; paint(); } })),
      el("label", {}, "Show", el("select", { change: event => { show = event.target.value; paint(); } }, [["all", "All plugins"], ["used", "Used by this workflow"], ["off", "Off or locked"]].map(([value, name]) => el("option", { value }, name))))),
    el("div", { id: "guard-list", class: "stack" }, muted("Loading"))));
  const list = root.querySelector("select");
  try {
    const found = await api(`${base}/workflows`);
    if (!found.length) return draw("guard-list", "none", () => [muted("No workflow found. Make one with the button New workflow.")]);
    if (!found.some(item => item.path === path)) path = found[0].path;
    list.replaceChildren(...found.map(item => el("option", { value: item.path, selected: item.path === path }, item.path)));
  } catch (error) { return draw("guard-list", error.message, () => [el("p", { class: "danger" }, `This is not available: ${error.message}`)]); }
  await read();
}

/** The entry for tabs(). on_change: the page can show a plan that is now old. */
export function guard_tab(address, on_change) {
  base = address;
  changed = on_change;
  return { id: "plugins", label: "Plugins & Guardrails", icon: "plug", group: "Build", open };
}
