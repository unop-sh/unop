// Runs and approvals. c is the page: {path(run, action), decide(item), url events, open(run), refresh(), name(item), remote}.
import { api, button, can, confirm, copy, draw, duration, el, inspector, is_me, json, muted, pill, quote, toast, when } from "/kit.js";

const WORDS = {
  RUNNING: ["Working", "ok"], WAITING_APPROVAL: ["Waiting for you", "warn"], PAUSED: ["Paused", "warn"],
  NEEDS_OPERATOR: ["Needs a check by a person", "danger"], SUCCEEDED: ["Done", "ok"], FAILED: ["Failed", "danger"],
  ROLLING_BACK: ["Undoing", "warn"], ROLLED_BACK: ["Undone", "muted"], ROLLBACK_FAILED: ["Undo failed", "danger"],
};
/** The status of a step or a call: [word, tone, plain English]. */
const PILLS = {
  LIVE: ["ok", "Ran now"], CACHED: ["muted", "Saved result of an earlier run"], ALLOWED: ["ok", "Your rules permit it"],
  BLOCKED: ["danger", "A rule or a hook refused it"], APPROVED: ["ok", "A person approved it"], DENIED: ["danger", "A person denied it"],
  EXPIRED: ["danger", "No person decided in time"], UNDONE: ["muted", "The change was undone"], UNDO_FAILED: ["danger", "The undo failed"],
  WAITING: ["warn", "Waits for a decision"], RUNNING: ["ok", "Working"], PLANNED: ["muted", "Not sent yet"], SENT: ["warn", "Sent, no answer yet"],
  UNKNOWN: ["danger", "The result is not known"], CANCELLED: ["muted", "Cancelled"], FAILED: ["danger", "Failed"], ABORTING: ["warn", "Stopping"],
  UNDOING: ["warn", "Undoing"], FAILED_CLEAN: ["danger", "Failed. Nothing is left behind"], FAILED_DIRTY: ["danger", "Failed. Some changes remain"],
};
const call_status = call => call.state === "APPLIED" ? call.decision === "APPROVED" ? "APPROVED" : call.risk === "read" || call.agent ? "LIVE" : "ALLOWED"
  : call.state === "DENIED" ? ["DENIED", "EXPIRED"].includes(call.decision) ? call.decision : "BLOCKED"
    : { WAITING_APPROVAL: "WAITING", DISPATCHED: "SENT" }[call.state] ?? call.state;
const step_status = step => step.cached ? "CACHED" : { SUCCEEDED: "LIVE", SUSPENDED: "WAITING" }[step.state] ?? step.state;
function status(name, extra = "") {
  const [tone, words] = Object.hasOwn(PILLS, name) ? PILLS[name] : ["warn", "Unknown state"];
  return [el("span", { class: `pill ${tone}` }, name === "RUNNING" ? el("span", { class: "dot pulse" }) : null, name), el("span", { class: "muted number" }, words + (extra && `, ${extra}`))];
}
export const state = name => {
  const [words, tone] = name === "WAITING_APPROVAL" && !can("approve") ? ["Waiting for an approval", "warn"] : Object.hasOwn(WORDS, name) ? WORDS[name] : [`Unknown state ${name}`, "warn"];
  return el("span", { class: `row ${tone}` }, el("span", { class: `dot ${name === "RUNNING" ? "pulse" : ""}` }), words);
};

/** The kernel writes a step of a subflow as name/step, and an undo as undo:name. */
const local = id => {
  const parts = String(id).split("/"), name = parts.pop();
  return parts.length ? `${name} (subflow ${parts.join(", ")})` : name;
};
export const step_words = id => id === "hook:run" ? "Hooks at the start and end of the run" : String(id).startsWith("undo:") ? `Undo: ${local(id.slice(5))}` : local(id);
export const undo_words = undo => undo ? `Can be undone. The undo action is ${local(undo)}.` : "Cannot be undone.";
const error_words = text => ["kill", "Stopped: kill"].includes(text) ? "A person stopped this run." : text;
const seen = new Set(["RUNNING", "WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR"]);
export const is_open = run => seen.has(run.state) && run.control !== "kill";

/** Do an action, show its result, and read the data again. A command can start and then refuse: that is not an HTTP error. */
export async function act(target, work, done, c) {
  if (target) target.disabled = true;
  try {
    const result = await work();
    if (result?.state === "NOT_ACCEPTED") toast(`This version is not accepted yet. A person must read its plan and accept it in a terminal${c.remote ? " on that server" : ""}.`,
      { bad: true, copy: `cd ${quote(result.directory ?? "")} && ${result.command}` });
    else if (result?.state === "REFUSED") toast(`That did not work: ${result.error}`, { bad: true });
    else if (typeof done === "function") done(result);
    else toast(done);
    return result;
  } catch (error) {
    toast(`That did not work: ${error.message}`, { bad: true });
  } finally {
    if (target) target.disabled = false;
    await c.refresh();
  }
}

function replayed(result) {
  if (result.result === "HIT") return toast("Replayed. The saved result is still valid. No model and no server was called.");
  toast(`The saved result is stale: ${result.component} changed. To run again, choose Run again from here at a step.`, { bad: true });
}

/** The actions that a run permits now. The buttons and the palette use the same list. */
export function commands(run, c) {
  const post = (label, action, done, ask, body = {}) => ({ label, action, tone: ask && "danger", run: async target => {
    if (!ask || await confirm(...ask)) await act(target, () => api(c.path(run, action), body), done, c);
  } });
  const found = [], waiting = (run.approvals?.length || c.waiting?.(run)) && run.control !== "kill";
  if (["PAUSED", "NEEDS_OPERATOR", "ROLLBACK_FAILED"].includes(run.state) || run.state === "WAITING_APPROVAL" && !waiting) found.push(post("Resume", "resume", "Resumed"));
  if (run.state === "RUNNING") found.push(post("Pause", "pause", "Pausing. An action that is already sent will finish."), post("Resume after a crash", "resume", "Resumed"));
  if (run.state === "SUCCEEDED") found.push(post("Replay", "replay", replayed));
  if (!["RUNNING", "ROLLING_BACK", "ROLLED_BACK"].includes(run.state)) {
    const calls = (run.steps ?? []).filter(step => !step.step.startsWith("undo:")).flatMap(step => step.calls ?? []).filter(call => call.risk === "mutate" && !call.agent);
    const left = calls.filter(call => ["APPLIED", "UNDO_FAILED"].includes(call.state)), fixed = left.filter(call => !call.undo).length;
    const nothing = run.steps && ["SUCCEEDED", "FAILED"].includes(run.state) && calls.every(call => ["PLANNED", "WAITING_APPROVAL", "DENIED", "CANCELLED"].includes(call.state));
    if (!nothing) found.push(post("Rollback", "rollback", "Rolled back", ["Undo this run?", `unop will undo the changes that ${run.workflow} made, newest first.\n`
      + (run.steps ? `${left.length - fixed} can be undone. ${fixed} cannot be undone and will stay.` : "A change without an undo action will stay."), "Undo the changes"]));
  }
  if (seen.has(run.state)) found.push(post("Stop", "kill", "Stopped", ["Stop this run?", "No new action will start. Changes that are already made will stay. You can undo them afterwards.", "Stop the run"]));
  return found.filter(item => can(item.action));
}

const decision = (item, grant, c) => target => act(target, () => api(c.decide(item), { grant }), result => toast(!grant ? "Denied. This action will not run." : result?.state === "WAITING_APPROVAL" ? "Your answer is recorded. More answers are necessary." : "Approved"), c);
const what = item => `${item.request?.op} ${item.request?.target}`;
function rest(item) {
  const { op, target, ...others } = item.request ?? {};
  return json(others);
}

/** ctx.approve: a question of the workflow. With an added driver, only 'unop resume' in a terminal can grant. */
const question = item => item.request?.connection === "ctx.approve";
const terminal_only = item => question(item) && item.request.args?.driver != null;
const effect = item => question(item) ? "The answer sends nothing and permits no later action." : undo_words(item.undo);

/** Who approved, who can approve, and the rule. The server makes the sentences. null: one answer decides. */
function voters(gates) {
  if (!gates) return [];
  if (gates.error) return [["Who approves", [el("span", { class: "danger" }, `The rule cannot be read: ${gates.error}`)]]];
  const votes = (gates.votes ?? []).map(vote => `${vote.principal} ${vote.granted ? "approved" : "denied"}${vote.principal === vote.gate ? "" : ` with ${vote.gate}`}`);
  return [["Who approves", [gates.rule]], ["So far", [...(gates.progress ?? []), ...(votes.length ? votes : ["Nobody has answered yet"])]],
    ["Still open", (gates.open ?? []).length ? [gates.open.map(gate => String(gate).replace(/#(\d+)$/, " (person $1)")).join(", ")] : []]].filter(([, lines]) => lines.length);
}
/** false: the page cannot give the answer of any open gate. */
const by_page = gates => !gates || (gates.open ?? []).some(gate => String(gate).split("#")[0] === "terminal");

export function approval(item, c) {
  const key = `${item.node ?? ""} ${item.approval_id}`;
  const answered = item.gates?.distinct && (item.gates.votes ?? []).some(vote => is_me(vote.principal));
  return el("article", { class: "card approval", tabindex: -1, "data-row": true, "data-key": `card ${key}` },
    el("h3", {}, `${c.name(item)}${item.workflow} wants to do this in step ${step_words(item.step)}`),
    el("dl", { class: "summary" }, [["What", [item.says ?? "See the request"]], ["Exactly", [el("code", { class: "request" }, what(item))]],
      ["Undo", [el("span", { class: item.undo || question(item) ? "" : "danger" }, effect(item))]], ...voters(item.gates)]
      .flatMap(([title, lines]) => [el("dt", {}, title), ...lines.map(line => el("dd", {}, line))])),
    el("p", {}, question(item) ? "The question. The text is from the workflow author:" : "Everything it will send:"), el("pre", { tabindex: 0, "aria-label": "Full request" }, rest(item)),
    el("div", { class: "row" },
      !can("approve") ? muted("You can read this. A person with the right to approve must answer.")
        : answered ? muted("You approved this. A different person must give the next approval.")
        : terminal_only(item) ? muted(`${item.request.args.driver} must decide. To approve, use a terminal on the server: unop resume ${item.run_id}`)
        : !by_page(item.gates) ? muted(`Another method must decide. To approve, use a terminal on the server: unop approve ${item.approval_id} --gate ${item.gates.open?.[0] ?? "NAME"}`)
          : button("Approve", event => decision(item, true, c)(event.currentTarget), { class: "primary", "data-key": `yes ${key}` }),
      !can("approve") ? null : button("Deny", event => decision(item, false, c)(event.currentTarget), { "data-key": `no ${key}` }),
      el("span", { class: "muted number push" }, `Expires ${when(item.expires_at)}`)));
}

const stopping = run => run.control === "kill" && ["WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR"].includes(run.state)
  ? el("p", {}, "This run was stopped. Choose Resume to close it. It will do nothing new.") : null;

export function draw_needs(approvals, runs, c) {
  const stuck = runs.filter(run => ["NEEDS_OPERATOR", "ROLLBACK_FAILED"].includes(run.state) || run.state === "WAITING_APPROVAL" && !c.waiting(run));
  draw("needs", [approvals, stuck], () => approvals.length + stuck.length === 0 ? [muted("Nothing needs you. Approvals show up here.")]
    : [...approvals.map(item => approval(item, c)), ...stuck.map(run => el("article", { class: "card approval" }, el("h3", {}, c.name(run) + run.workflow), state(run.state),
      stopping(run), el("div", { class: "row" }, button("See this run", () => c.open(run), { "data-key": `see ${run.run_id}` }))))]);
}

export const run_list = (runs, c, current) => el("ul", { class: "runs" }, runs.map(run => el("li", {}, el("button", {
  type: "button", "data-key": `run ${run.node ?? ""} ${run.run_id}`, "data-row": true, "aria-current": current(run) && "true", click: () => c.open(run) },
el("span", {}, c.name(run) + run.workflow), state(run.state), el("time", { class: "muted" }, when(run.created_at))))));

/** An action without an answer: only a person who looks at the other system knows its effect. */
function unknown(run, c) {
  const calls = run.state !== "NEEDS_OPERATOR" || run.control === "kill" ? [] : run.steps.flatMap(step => step.calls ?? []).filter(call => call.state === "UNKNOWN" && call.risk === "mutate");
  const answer = (call, effect, label) => button(label, async event => {
    const target = event.currentTarget;
    if (await confirm(`${label}?`, "unop writes your answer and your name to the journal, and the run continues from there. Look at the other system first.", label, { request: what(call), tone: "primary" }))
      await act(target, () => api(c.path(run, "settle"), { calls: { [call.call_id]: effect } }), "Recorded. The run continues.", c);
  }, { "data-key": `settle ${effect} ${call.call_id}` });
  return calls.map(call => el("article", { class: "card approval" }, el("h3", {}, "Was this done?"), el("code", { class: "request" }, what(call)),
    muted("unop sent it and got no answer. It will not send it again by itself. Look at the other system, then answer."),
    can("settle") ? el("div", { class: "row" }, answer(call, "applied", "It was done"), answer(call, "failed", "It was not done")) : null));
}

const STEERS = { WAITING: "Waits for the next AI call", GIVEN: "Given to the AI", REFUSED: "Refused by a hook" };
/** Directives to the AI of this run. Only a run that is open can get one. */
function steering(run, c) {
  const list = Array.isArray(run.steers) ? run.steers : [];
  const send = event => {
    event.preventDefault();
    const text = event.target.querySelector("input");
    act(event.target.querySelector("button"), async () => {
      const result = await api(c.path(run, "steer"), { message: text.value });
      text.value = "";
      return result;
    }, "Steered. The next AI call of this run gets it.", c);
  };
  const open = is_open(run) && can("steer");
  if (!list.length && !open) return null;
  return el("div", { class: "stack" },
    list.length ? el("ul", { class: "calls", "aria-label": "Directives" }, list.map(item => el("li", {}, `${item.message} `, el("span", { class: "muted" }, STEERS[item.state] ?? "")))) : null,
    open ? el("form", { class: "stack", submit: send }, el("label", { for: "steer-text" }, "Steer: tell the AI something"),
      el("input", { id: "steer-text", type: "text", required: true, maxlength: 4000, autocomplete: "off", "data-key": `steer ${run.run_id}` }),
      muted("It cannot give new permissions or approve an action."), el("button", { type: "submit", "data-key": "steer" }, "Steer")) : null);
}

function step_item(run, step, c) {
  const again = async event => {
    const target = event.currentTarget;
    if (await confirm("Run again from here?", `This starts a new run. It uses the saved results of the steps before ${step_words(step.step)} and runs the rest for real.`, "Start the new run", { tone: "primary" }))
      await act(target, () => api(c.path(run, "fork"), { from: step.step }), result => c.started(result, run), c);
  };
  const tokens = Object.values(step.calls ?? []).reduce((sum, call) => sum + (call.tokens ?? 0), 0);
  const extra = [duration(step.duration_s), step.attempt > 1 ? `attempt ${step.attempt}` : "", tokens ? `${tokens.toLocaleString()} tokens` : ""].filter(Boolean).join(", ");
  return el("li", {}, el("div", { class: "row" }, el("h3", {}, step_words(step.step)), ...status(step_status(step), extra)),
    step.error ? el("pre", { class: "danger" }, error_words(step.error)) : null,
    el("ul", { class: "calls" }, (step.calls ?? []).map(call => el("li", {}, el("div", { class: "row" }, ...status(call_status(call)), call.decided_by ? el("span", { class: "muted" }, `Decided by ${call.decided_by}`) : null),
      el("code", {}, what(call)), el("details", { "data-key": call.call_id }, el("summary", { "data-key": `open ${call.call_id}` }, "Details"),
        el("p", {}, call.risk === "read" || call.agent ? "Changes nothing by itself." : undo_words(call.undo)), el("pre", {}, json(call.request)))))),
    ["SUCCEEDED", "FAILED", "ROLLED_BACK"].includes(run.state) && !String(step.step).includes(":") && can("fork")
      ? el("div", {}, button("Run again from here", again, { class: "quiet", "data-key": `again ${step.step} ${step.attempt}` })) : null);
}

/** Digests, commands, events, and raw data. A novice does not open it. */
function expert(run, c) {
  const id = run.run_id, place = el("div", {});
  const events = el("details", { "data-key": "events", toggle: async () => {
    if (!events.open || place.firstChild) return;
    try {
      const rows = await api(c.path(run, "events"));
      place.replaceChildren(inspector(`run ${id}`, () => rows).node);
    } catch (error) { place.replaceChildren(el("p", { class: "danger" }, `The events are not available: ${error.message}`)); }
  } }, el("summary", { "data-key": "events" }, "Events"), place);
  return el("details", { class: "expert", "data-key": "expert" }, el("summary", { "data-key": "expert" }, "Details for experts"), el("div", { class: "stack" },
    el("div", { class: "row" }, pill("run ID", id), run.code_digest ? pill("code digest", run.code_digest) : null, run.manifest_digest ? pill("manifest digest", run.manifest_digest) : null,
      (run.approvals ?? []).map(item => pill("approval ID", item.approval_id))),
    el("div", { class: "row" }, [`unop resume ${id}`, `unop logs ${id} -f --jsonl`, `unop replay ${id}`, `unop rollback ${id}`].map(command => pill("command", command))),
    events, el("details", { "data-key": "raw" }, el("summary", { "data-key": "raw" }, "Raw JSON"),
      el("div", { class: "stack" }, el("div", {}, button("Copy JSON", () => copy("JSON", json(run)), { class: "quiet" })), el("pre", { tabindex: 0, "aria-label": "Raw JSON" }, json(run))))));
}

/** The two parts of the time. A run of an older version has no numbers. */
const times = run => run.exec_ms == null ? null : muted(`Worked for ${duration(run.exec_ms / 1000)}. Waited ${duration((run.wait_ms ?? 0) / 1000)} for a person.`);

export const run_view = (run, c) => [
  el("div", { class: "row" }, state(run.state), pill("run ID", run.run_id)), times(run), stopping(run),
  ...(run.approvals ?? []).filter(() => run.control !== "kill").map(item => approval({ ...item, node: run.node, workspace: run.workspace, workflow: run.workflow }, c)),
  ...unknown(run, c),
  el("div", { class: "row" }, c.trace && run.steps.length ? button("Show in Studio", () => c.trace(run), { "data-key": "trace" }) : null, commands(run, c).map(item => button(item.label, event => item.run(event.currentTarget), { class: item.tone, "data-key": item.label }))),
  run.error ? el("pre", { class: "danger" }, error_words(run.error)) : null,
  run.output != null ? el("div", {}, el("h3", {}, "Result"), el("pre", { tabindex: 0, "aria-label": "Result" }, json(run.output))) : null,
  steering(run, c),
  run.steps.length ? el("ol", { class: "timeline", role: "list" }, run.steps.map(step => step_item(run, step, c))) : muted("No step has started yet."),
  expert(run, c)];

/** Palette entries for runs and approvals. */
export function palette_items(runs, approvals, current, c) {
  const run_name = run => `${c.name(run)}${run.workflow}`;
  const first = current ? [current, ...runs.filter(run => run.run_id !== current.run_id || run.node !== current.node)] : runs;
  return [
    ...(can("approve") ? approvals : []).flatMap(item => (terminal_only(item) || !by_page(item.gates) ? [false] : [true, false]).map(grant => ({ label: `${grant ? "Approve" : "Deny"}: ${what(item)}`, hint: `${run_name(item)} ${item.approval_id}`,
      run: async () => {
        if (await confirm(grant ? "Approve this action?" : "Deny this action?", effect(item), grant ? "Approve" : "Deny", { request: `${what(item)}\n${rest(item)}`, tone: grant ? "primary" : "danger" }))
          await decision(item, grant, c)(null);
      } }))),
    ...first.flatMap(run => [{ label: `Open run: ${run_name(run)}`, hint: `${run.run_id} ${run.state}`, run: () => c.open(run) },
      ...(is_open(run) && can("steer") ? [{ label: `Steer: ${run_name(run)}`, hint: run.run_id, run: () => c.open(run, "steer-text") }] : []),
      ...commands(run, c).map(item => ({ label: `${item.label}: ${run_name(run)}`, hint: run.run_id, run: () => item.run(null) }))]),
  ];
}
