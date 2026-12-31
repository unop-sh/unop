// The views "Connections", "Metrics", and "Audit" of the daemon page and the hub page.
import { bar, button, duration, el, icon, muted, pill, when } from "/kit.js";

const table = (names, rows) => el("div", { class: "scroll" }, el("table", {}, el("thead", {}, el("tr", {}, names.map(name => el("th", { scope: "col" }, name)))), el("tbody", {}, rows)));
const cells = (...values) => el("tr", {}, values.map(value => el("td", {}, value)));

/** What the workflows can reach. A secret shows as its name, never as its value. */
export function connections_view({ connections, packs }) {
  if (!connections.length) return [muted("No workflow names a connection.")];
  const names = files => files.map(file => file.replace(/\/workflow\.py$/, "")).join(", ");
  return [
    el("div", { class: "cards" }, connections.map(item => el("article", { class: "card" }, el("div", { class: "row spread" }, el("h3", { class: "row" }, icon("link"), item.name), el("span", { class: "tag" }, item.type)),
      item.base_url ? el("code", {}, item.base_url) : null, el("div", { class: "row" }, item.pack ? el("span", { class: "tag" }, `pack ${item.pack}`) : null, item.methods.map(method => el("span", { class: "tag" }, method)),
        item.secret_ref ? el("span", { class: "tag" }, icon("key"), item.secret_ref) : null),
      muted(`Used by ${names(item.workflows)}`)))),
    ...(packs.length ? [el("h3", {}, "Packs"), table(["Pack", "Connections", "Workflows", "Digest"], packs.map(pack => cells(pack.ref, pack.connections.join(", "), names(pack.workflows), el("code", {}, pack.digest.slice(0, 12)))))] : [])];
}

const WORDS = { "approval.GRANTED": "approved", "approval.DENIED": "denied", "approval.EXPIRED": "approval expired", "run.steer": "steered", "run.ROLLING_BACK": "started a rollback", "control.pause": "paused", "control.kill": "stopped", "call.APPLIED": "settled: it was done", "call.FAILED": "settled: it was not done" };
export const audit_view = (rows, open) => !rows.length ? [muted("No person decided or changed anything yet.")]
  : [table(["When", "Who", "What", "Workflow", "Details"], rows.map(row => cells(el("time", {}, when(row.at)), row.actor ?? "unop", WORDS[row.type] ?? row.type,
    row.workflow ? button(row.workflow, () => open(row), { class: "quiet", "data-row": true, "data-key": `audit ${row.seq}` }) : "", row.detail ?? "")))];

/** The text of GET /metrics as a list of {name, labels, value}. */
export function samples(text) {
  const found = [];
  for (const line of text.split("\n")) {
    const [, name, labels = "", value] = line.match(/^([a-z_]+)(?:\{(.*)\})? (\S+)$/) ?? [];
    if (name) found.push({ name, value: value === "+Inf" ? Infinity : Number(value), labels: Object.fromEntries([...labels.matchAll(/([a-z_]+)="((?:[^"\\]|\\.)*)"/g)].map(([, key, text]) => [key, text.replace(/\\(.)/g, (_, c) => c === "n" ? "\n" : c)])) });
  }
  return found;
}
export async function read_metrics() {
  const reply = await fetch("/metrics");
  if (!reply.ok) throw new Error(`The server answered ${reply.status}.`);
  return samples(await reply.text());
}

const STATES = { SUCCEEDED: ["Done", "ok"], FAILED: ["Failed", "danger"], WAITING_APPROVAL: ["Waited for an approval", "warn"], NEEDS_OPERATOR: ["Needed a check by a person", "danger"], ROLLED_BACK: ["Undone", "muted"], ROLLBACK_FAILED: ["Undo failed", "danger"], PAUSED: ["Paused", "warn"] };
const chart = (title, rows, empty, show = value => value.toLocaleString()) => {
  const most = Math.max(...rows.map(row => row[1]), 0);
  return el("section", { class: "card", "aria-label": title }, el("h3", {}, title), most ? el("ul", { class: "bars" }, rows.map(([name, value, tone]) => el("li", { title: `${name}: ${show(value)}` },
    el("span", {}, tone ? el("span", { class: `dot ${tone}` }) : null, name), bar(value / most), el("span", { class: "number" }, show(value))))) : muted(empty));
};
/** facts: more tiles, [label, value, tone]. keep: which samples count. */
export function metrics_view(all, facts = [], keep = () => true) {
  const some = all.filter(item => keep(item.labels)), sum = (name, test = () => true) => some.filter(item => item.name === name && test(item.labels)).reduce((total, item) => total + item.value, 0);
  const by = (name, label, test = () => true) => {
    const found = new Map();
    for (const item of some) if (item.name === name && label(item.labels) && test(item.labels)) found.set(label(item.labels), (found.get(label(item.labels)) ?? 0) + item.value);
    return [...found].sort((a, b) => b[1] - a[1]);
  };
  const started = labels => labels.state === "RUNNING", good = sum("unop_runs_total", labels => labels.state === "SUCCEEDED"), bad = sum("unop_runs_total", labels => labels.state === "FAILED");
  const steps = [...new Set(some.filter(item => item.name === "unop_run_exec_ms_bucket").map(item => Number(item.labels.le.replace("+Inf", "Infinity"))))].sort((a, b) => a - b);
  let before = 0;
  const times = steps.map((le, index) => {
    const until = sum("unop_run_exec_ms_bucket", labels => Number(labels.le.replace("+Inf", "Infinity")) === le), count = until - before;
    before = until;
    return [le === Infinity ? `more than ${duration(steps[index - 1] / 1000)}` : `up to ${duration(le / 1000)}`, count];
  }).filter(([, count]) => count);
  const total = name => sum(`${name}_sum`) / (sum(`${name}_count`) || 1);
  const tiles = [["Runs started", sum("unop_runs_total", started)], ["Ended well", good + bad ? `${Math.round(100 * good / (good + bad))}%` : "-"], ["Wait for an approval now", sum("unop_runs_waiting_approval"), "warn"], ["Need a check now", sum("unop_runs_needs_operator"), "danger"],
    ["Average working time", sum("unop_run_exec_ms_count") ? duration(total("unop_run_exec_ms") / 1000) : "-"], ["Average wait for a person", sum("unop_run_wait_ms_count") ? duration(total("unop_run_wait_ms") / 1000) : "-"], ...facts];
  const failures = by("unop_step_failures_total", labels => labels.step && `${labels.workflow}: ${labels.step}`).slice(0, 8);
  return [tiles_view(tiles),
    el("div", { class: "charts" }, chart("How often a run came to a state", by("unop_runs_total", labels => labels.state, labels => labels.state in STATES).map(([state, value]) => [STATES[state][0], value, STATES[state][1]]), "No run has ended yet."),
      chart("Working time of the ended runs", times, "No run has ended yet."), chart("Runs of each workflow", by("unop_runs_total", labels => labels.workflow, started).slice(0, 8), "No run has started yet."),
      chart("Steps that failed most", failures, "No step has failed.")),
    el("div", { class: "row" }, muted("Prometheus can read these numbers."), pill("address", `${location.origin}/metrics`))];
}
export const tiles_view = tiles => el("dl", { class: "tiles" }, tiles.map(([name, value, tone]) => el("div", { class: "tile" }, el("dt", {}, tone && value ? el("span", { class: `dot ${tone}` }) : null, name), el("dd", {}, typeof value === "number" ? value.toLocaleString() : value))));
