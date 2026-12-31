// All servers as a pyramid: this hub, the hubs below it, and one cell for each server. A click on a hub goes one level down.
import { $, button, draw, el, icon, morph, muted, svg } from "/kit.js";

/** The health of a server: [tone, sign in the cell, words]. The sign says the same as the color. */
const HEALTH = { offline: ["danger", "×", "Does not answer"], stopped: ["danger", "■", "Stopped"], check: ["danger", "!", "Needs a check by a person"], waits: ["warn", "?", "Waits for an approval"], works: ["ok", "▸", "Works now"], quiet: ["muted", "", "Answers, no open run"] };
const parent = name => name.split(".").slice(0, -1).join(".");
const below = (name, region) => !region || name === region || name.startsWith(`${region}.`);

export function health(node, busy) {
  if (!node.reachable) return "offline";
  if (node.halted) return "stopped";
  const { check, waits, works } = busy.get(node.name) ?? {};
  return check ? "check" : waits ? "waits" : works ? "works" : "quiet";
}
/** For each server: how many runs need a check, wait, or work. */
export function busy(runs, approvals) {
  const found = new Map(), add = (name, key) => { const row = found.get(name) ?? { check: 0, waits: 0, works: 0 }; row[key]++; found.set(name, row); };
  for (const item of approvals) add(item.node, "waits");
  for (const run of runs) if (["NEEDS_OPERATOR", "ROLLBACK_FAILED"].includes(run.state)) add(run.node, "check"); else if (["RUNNING", "ROLLING_BACK"].includes(run.state)) add(run.node, "works");
  return found;
}

/** card(node) makes the card of a server. open(node) shows its details. The result: draw(nodes, runs, approvals), and show(region). */
export function fleet({ card, open }) {
  const form = $("fleet-filter").elements;
  let nodes = [], work = new Map(), lines = [];
  form.health.append(...Object.entries(HEALTH).map(([key, [, , words]]) => el("option", { value: key }, words)));
  $("keys").append(...Object.values(HEALTH).map(([tone, sign, words]) => el("span", {}, el("span", { class: `cell ${tone}`, "aria-hidden": "true" }, sign), words)));
  const state = node => health(node, work);
  const hubs = () => nodes.filter(node => node.kind === "hub");

  function matches(node) {
    const words = form.words.value.toLowerCase().split(/\s+/).filter(Boolean), text = `${node.name} ${node.url ?? ""} ${node.workspaces.map(space => space.name).join(" ")}`.toLowerCase();
    return below(node.name, form.region.value) && (!form.health.value || state(node) === form.health.value) && words.every(word => text.includes(word))
      && (!form.role.value || form.role.value === (node.kind === "hub" ? "hub" : node.mode)) && (!form.waits.checked || Boolean(work.get(node.name)?.waits));
  }
  function cell(node) {
    const [tone, sign, words] = HEALTH[state(node)], waits = work.get(node.name)?.waits;
    const text = `${node.name}: ${words}${waits ? `, ${waits} open approval${waits === 1 ? "" : "s"}` : ""}`;
    return el("button", { type: "button", class: `cell ${tone}`, "data-row": true, "data-key": `cell ${node.name}`, "aria-label": text, title: text, click: () => open(node) }, state(node) === "waits" ? Math.min(waits, 9) : sign);
  }
  /** One block for each hub of the next level, and one block for the servers directly on this hub. */
  function map(found) {
    const here = form.region.value, blocks = new Map();
    for (const hub of hubs()) if (parent(hub.name) === here) blocks.set(hub.name, []);
    for (const node of found) {
      if (node.name === here || node.kind === "hub" && blocks.has(node.name)) continue;
      const key = [...blocks.keys()].find(name => below(node.name, name)) ?? "";
      if (!blocks.has(key)) blocks.set(key, []);
      if (node.kind !== "hub") blocks.get(key).push(node);
    }
    const known = new Map(nodes.map(node => [node.name, node])), shown = [...blocks].filter(([name, list]) => list.length || found.some(node => node.name === name));
    lines = shown.map(([name]) => name === "" || known.get(name).reachable);
    const regions = shown.map(([name, list]) => el("section", { class: "region", "aria-label": name || "Servers directly on this hub" },
      name ? el("button", { type: "button", "data-row": true, "data-key": `region ${name}`, title: `Show only ${name}`, click: () => show(name) }, icon("fleet"), el("span", {}, name.slice(here ? here.length + 1 : 0)), el("span", { class: known.get(name).reachable ? "muted number" : "danger" }, known.get(name).reachable ? `${list.filter(node => node.reachable).length}/${list.length}` : "no answer"))
        : el("p", { class: "muted row" }, "Directly on this hub"),
      el("div", { class: "cells" }, list.map(cell))));
    return [svg("svg", { "aria-hidden": "true" }), el("div", { class: "top" }, icon("fleet"), here || "This hub"), regions.length ? el("div", { class: `regions ${regions.length < 5 ? "few" : ""}` }, regions) : muted("No server matches.")];
  }
  /** The lines from the hub to each block. */
  function connect() {
    const root = $("map"), lead = root.querySelector(".top");
    if (!lead || !root.offsetWidth) return;
    const frame = root.getBoundingClientRect(), from = lead.getBoundingClientRect(), x = from.left + from.width / 2 - frame.left, y = from.bottom - frame.top;
    root.querySelector("svg").replaceChildren(...[...root.querySelectorAll(".region")].map((item, index) => {
      const box = item.getBoundingClientRect(), a = box.left + box.width / 2 - frame.left, b = box.top - frame.top, middle = (y + Math.min(b, y + 32)) / 2;
      return svg("path", { d: `M${x} ${y}C${x} ${middle + 8} ${a} ${middle - 8} ${a} ${b}`, class: lines[index] ? "" : "danger" });
    }));
  }
  new ResizeObserver(connect).observe($("map"));

  function update() {
    const here = form.region.value, found = nodes.filter(matches), regions = ["", ...hubs().map(node => node.name)];
    if (regions.join() !== [...form.region.options].map(option => option.value).join()) {
      form.region.replaceChildren(...regions.map(name => el("option", { value: name }, name || "All")));
      form.region.value = regions.includes(here) ? here : "";
    }
    const servers = found.filter(node => node.kind !== "hub"), all = nodes.filter(node => node.kind !== "hub");
    $("fleet-count").textContent = `${servers.length} of ${all.length} servers`;
    const path = here ? here.split(".") : [];
    draw("crumbs", here, () => path.length ? [button("All servers", () => show(""), { "data-key": "crumb" }), ...path.flatMap((part, index) => ["/", button(part, () => show(path.slice(0, index + 1).join(".")), { "aria-current": index === path.length - 1 && "true", "data-key": `crumb ${index}` })])] : []);
    const facts = found.map(node => [node, work.get(node.name)]);
    draw("map", [here, facts], () => map(found));
    connect();
    draw("nodes", [facts, here], () => found.length ? [el("div", { class: "cards" }, found.slice(0, 24).map(card)), found.length > 24 ? muted(`${found.length - 24} more. Use the map or the filter.`) : null] : [muted(nodes.length ? "No server matches." : "No server is configured.")]);
  }
  const show = region => morph(() => { form.region.value = region; update(); });
  $("fleet-filter").addEventListener("input", update);
  $("fleet-filter").addEventListener("submit", event => event.preventDefault());
  return { show, draw(...data) { nodes = data[0]; work = busy(data[1], data[2]); update(); } };
}
