// Shared parts of the daemon page and the hub page.
// Every value from the API is hostile text. It reaches the page through textContent only.
export const $ = id => document.getElementById(id);

// Show control and direction characters as codes: they can make a request look like a different request.
export const visible = value => String(value ?? "").replace(/[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/g,
  c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));

export function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(options)) {
    if (typeof value === "function") node.addEventListener(name, value);
    else if (value === true) node.setAttribute(name, "");
    else if (value !== false && value != null) node.setAttribute(name, value);
  }
  node.append(...children.flat().filter(child => child != null).map(child => child instanceof Node ? child : visible(child)));
  return node;
}
const SVG = "http://www.w3.org/2000/svg";
export function svg(tag, options = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(options)) node.setAttribute(name, value);
  node.append(...children);
  return node;
}
/** Small line pictures on a field of 16 x 16. Each one stands next to a word. */
const ICONS = {
  home: "M2.5 7 8 2.5 13.5 7v6.5h-4v-4h-3v4h-4z", runs: "M2.5 4h11M2.5 8h7M2.5 12h4M11 9.5l3 2-3 2z", live: "M1.5 8h3l2-5 3 10 2-5h3", approve: "M8 1.5 13.5 4v4c0 3-2.3 5.3-5.5 6.5C4.8 13.3 2.5 11 2.5 8V4zM5.5 8l2 2 3-3.5",
  flow: "M2 3h4v3H2zM10 10h4v3h-4zM4 6v3a2.5 2.5 0 0 0 2.5 2.5H10", studio: "M2 2.5h5v4H2zM9 9.5h5v4H9zM9 2.5h5v3H9zM2 10.5h5v3H2zM7 4.5h2M4.5 6.5v4", link: "M6.5 9.5l3-3M7 4.5l1.5-1.5a3 3 0 0 1 4.5 4.5L11.5 9M9 11.5 7.5 13A3 3 0 0 1 3 8.5L4.5 7",
  fleet: "M8 1.5v4M8 5.5 3 10M8 5.5 13 10M8 5.5V10M1.5 10h3v3.5h-3zM6.5 10h3v3.5h-3zM11.5 10h3v3.5h-3z", laptop: "M3 3h10v7.5H3zM1.5 13h13", chart: "M2 13.5h12M4 11V7M8 11V3M12 11V5.5", list: "M5.5 4H14M5.5 8H14M5.5 12H14M2 4h.5M2 8h.5M2 12h.5",
  menu: "M2 4h12M2 8h12M2 12h12", panel: "M2 2.5h12v11H2zM2 6h12", search: "M7 2.5a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9M10.5 10.5 14 14", ask: "M8 14.5a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13M6 6a2 2 0 1 1 2.8 1.8c-.6.3-.8.7-.8 1.2M8 11.5v.1",
  undo: "M5.5 2.5 2.5 5.5l3 3M2.5 5.5H10a3.5 3.5 0 0 1 0 7H6", key: "M5 13a3 3 0 1 0 0-6 3 3 0 0 0 0 6M7.2 7.8 13 2M11 4l2 2", agent: "M3 5.5h10v7H3zM8 5.5V2.5M6 8.5v1M10 8.5v1", hook: "M9 2v7a3 3 0 1 1-6 0", code: "M5 4.5 1.5 8 5 11.5M11 4.5 14.5 8 11 11.5", lock: "M3.5 7h9v6.5h-9zM5.5 7V4.5a2.5 2.5 0 0 1 5 0V7", plug: "M5.5 1.5v3M10.5 1.5v3M3.5 4.5h9V7a4.5 4.5 0 0 1-9 0zM8 11.5v3", route: "M3 13V9a3 3 0 0 1 3-3h7M10 3l3 3-3 3M3 3v6",
};
export const icon = name => svg("svg", { class: "icon", viewBox: "0 0 16 16", "aria-hidden": "true" }, svg("path", { d: ICONS[name] ?? ICONS.panel }));
/** A horizontal bar. share: 0 to 1. A value of more than 0 stays visible. */
export const bar = share => svg("svg", { class: "bar", "aria-hidden": "true" }, svg("rect", { width: `${share > 0 ? Math.max(1, share * 100) : 0}%`, height: 8, rx: 4 }));
/** Change the page with a cross-fade, if the browser can do that and the person permits motion. */
export const morph = change => document.startViewTransition && !matchMedia("(prefers-reduced-motion: reduce)").matches && !document.hidden ? void document.startViewTransition(change) : change();
export const muted = text => el("p", { class: "muted" }, text);
export const button = (label, click, options = {}) => el("button", { type: "button", click, ...options }, label);
export const json = value => typeof value === "string" ? value : JSON.stringify(value, null, 2);
export const when = seconds => new Date(seconds * 1000).toLocaleString();
export const quote = text => /^[\w./-]+$/.test(text) ? text : `'${text.replaceAll("'", `'\\''`)}'`;
export const duration = seconds => seconds == null ? "" : seconds < 1 ? `${Math.round(seconds * 1000)} ms`
  : seconds < 60 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;

export async function api(path, body, method = "POST") {
  const response = await fetch(path, body === undefined ? { method: method === "POST" ? "GET" : method } : {
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (response.status === 401 && path !== "/login") {
    location.assign("/login");
    throw new Error("Sign in again.");
  }
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { /* the status below is the message */ }
  if (!response.ok) throw new Error(data?.error || `The server answered ${response.status}.`);
  return data;
}

// Toasts. A success goes away. A problem stays until a person closes it.

const toasts = el("div", { class: "toasts", role: "status" });
export function toast(text, { bad = false, copy: command } = {}) {
  const stays = bad || command;
  const node = el("div", { class: `toast ${bad ? "danger" : ""}` }, el("span", {}, text));
  if (command) node.append(button("Copy command", () => copy("command", command)));
  if (stays) node.append(button("Close", () => node.remove(), { class: "quiet" }));
  else setTimeout(() => node.remove(), 5000);
  toasts.append(node);
  while (toasts.children.length > 4) toasts.firstChild.remove();
}

export async function copy(label, text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {  // the clipboard needs https or this computer
    const area = el("textarea", { readonly: true }, "");
    area.value = text;
    document.body.append(area);
    area.select();
    const done = document.execCommand("copy");
    area.remove();
    if (!done) return toast(`Your browser did not copy it. Copy this text:\n${text}`, { bad: true });
  }
  toast(`Copied ${label}`);
}
export const pill = (label, text) => el("button", { type: "button", class: "copy", "data-label": label, "data-key": `copy ${label} ${text}`,
  "aria-label": `Copy ${label} ${text}`, click: () => copy(label, text) }, text);

// Dialogs.

const question = el("dialog", { "aria-labelledby": "confirm-title" });
/** Ask before an action. Enter on the first focus cancels. */
export function confirm(title, text, yes, { request, tone = "danger" } = {}) {
  question.replaceChildren(el("form", { method: "dialog" }, el("h2", { id: "confirm-title" }, title), el("p", {}, text),
    request ? el("pre", { tabindex: 0, "aria-label": "Full request" }, request) : null,
    el("div", { class: "row" }, el("button", { value: "no", autofocus: true }, "Cancel"), el("button", { value: "yes", class: tone }, yes))));
  question.returnValue = "no";
  question.showModal();
  return new Promise(resolve => question.addEventListener("close", function done() {
    if (question.open) return;  // the late event of the question before this one
    question.removeEventListener("close", done);
    resolve(question.returnValue === "yes");
  }));
}

/** The command palette. items() gives [{label, hint, run}] each time that it opens. */
const search = el("input", { type: "text", role: "combobox", "aria-expanded": "true", "aria-controls": "palette-list", "aria-label": "Search or run a command",
  autocomplete: "off", spellcheck: "false", placeholder: "Search workflows, runs, and actions" });
const list = el("ul", { id: "palette-list", role: "listbox", "aria-label": "Commands" });
const palette = el("dialog", { class: "palette", "aria-label": "Command palette" }, search, list);
let items = () => [], all = [], found = [], active = 0;
const more = [];
/** Add entries of a panel to the palette. */
export const commands = supply => { more.push(supply); };
function show_items() {
  const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
  found = all.filter(item => words.every(word => `${item.label} ${item.hint ?? ""}`.toLowerCase().includes(word))).slice(0, 50);
  active = Math.max(0, Math.min(active, found.length - 1));
  list.replaceChildren(...found.map((item, index) => el("li", { role: "option", id: `option-${index}`, "aria-selected": String(index === active),
    click: () => choose(index) }, el("span", {}, item.label), el("span", {}, item.hint ?? ""))), ...(found.length ? [] : [el("li", {}, "Nothing matches.")]));
  if (found.length) search.setAttribute("aria-activedescendant", `option-${active}`); else search.removeAttribute("aria-activedescendant");
  list.children[active]?.scrollIntoView({ block: "nearest" });
}
function choose(index) {
  const item = found[index];
  if (!item) return;
  palette.close();
  item.run();
}
search.addEventListener("input", () => { active = 0; show_items(); });
search.addEventListener("keydown", event => {
  const move = { ArrowDown: 1, ArrowUp: -1 }[event.key];
  if (move) { active = (active + move + found.length) % (found.length || 1); show_items(); }
  else if (event.key === "Enter") choose(active);
  else return;
  event.preventDefault();
});
palette.addEventListener("click", event => { if (event.target === palette) palette.close(); });
export function open_palette() {
  if (question.open) return;
  if (palette.open) return palette.close();
  all = [...more.flatMap(supply => supply()), ...items(), { label: "Switch between dark and light", hint: "theme", run: toggle_theme }, { label: "Use the theme of the system", hint: "theme", run: () => set_theme(null) }];
  search.value = "";
  active = 0;
  palette.showModal();
  show_items();
}

// Theme.

export function set_theme(name) {
  if (name) document.documentElement.dataset.theme = name; else delete document.documentElement.dataset.theme;
  try { if (name) localStorage.setItem("unop-theme", name); else localStorage.removeItem("unop-theme"); } catch { /* this page only */ }
}
export function toggle_theme() {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : !matchMedia("(prefers-color-scheme: light)").matches;
  set_theme(dark ? "light" : "dark");
}

// Drawer: details beside the list. It is not modal, so the list stays usable.

const drawer_title = el("h2", { tabindex: -1, id: "drawer-title" }), drawer_body = el("div", { id: "drawer-body", class: "stack" });
const drawer = el("aside", { class: "drawer", id: "drawer", "aria-labelledby": "drawer-title", inert: true },
  el("div", { class: "row spread" }, drawer_title, button("Close", () => close_drawer(), { class: "quiet" })), drawer_body);
let opener = null, closed = () => {};
export function open_drawer(title, on_close = () => {}) {
  const from = document.activeElement;
  if (!drawer.contains(from)) opener = from?.dataset?.key ?? opener;
  drawer_title.textContent = visible(title);
  closed = on_close;
  drawer.classList.add("open");
  drawer.inert = false;
  drawer_title.focus({ preventScroll: true });
}
export function close_drawer() {
  if (drawer.inert) return;
  drawer.classList.remove("open");
  drawer.inert = true;
  closed();
  by_key(document, opener)?.focus();
}

const by_key = (root, key) => key == null ? null : [...root.querySelectorAll("[data-key]")].find(item => item.dataset.key === key);
/** Rebuild a region only if its data changed. Keep the focus, the typed text, and the open details. */
export function draw(id, data, build) {
  const node = $(id), text = JSON.stringify(data);
  if (node.drawn === text) return;
  node.drawn = text;
  const inside = node.contains(document.activeElement), focus = inside ? document.activeElement.dataset.key : null;
  const open = new Set([...node.querySelectorAll("details[open]")].map(item => item.dataset.key));
  const typed = new Map([...node.querySelectorAll("input, textarea")].map(item => [item.dataset.key, item.value]));
  node.replaceChildren(...build(data).filter(Boolean));
  for (const item of node.querySelectorAll("input, textarea")) if (typed.has(item.dataset.key)) item.value = typed.get(item.dataset.key);
  for (const item of node.querySelectorAll("details")) if (open.has(item.dataset.key)) item.open = true;
  if (inside) (by_key(node, focus) ?? (id === "drawer-body" ? drawer_title : node.closest("section")?.querySelector("[tabindex='-1']")))?.focus({ preventScroll: true });
}

/** Journal events as text, with a filter and a copy button. key keeps the filter between two builds. */
const filters = new Map();
export function inspector(key, rows) {
  const box = el("div", { class: "log", tabindex: 0, role: "region", "aria-label": "Events" }), count = el("span", { class: "muted number", role: "status" });
  const line = row => `${new Date(row.at * 1000).toLocaleTimeString()}  ${row.type}  ${row.step ?? row.run_id ?? ""}`;
  let shown = [];
  const show = () => {
    const words = (filters.get(key) ?? "").toLowerCase().split(/\s+/).filter(Boolean);
    shown = rows().filter(row => { const text = JSON.stringify(row).toLowerCase(); return words.every(word => text.includes(word)); });
    const open = new Set([...box.querySelectorAll("details[open]")].map(item => item.dataset.key));
    box.replaceChildren(...shown.map(row => {
      const item = el("details", { "data-key": `event ${row.seq}` }, el("summary", { class: "mono" }, line(row)), el("pre", {}, json(row)));
      item.open = open.has(item.dataset.key);
      return item;
    }), ...(shown.length ? [] : [muted("No event yet.")]));
    count.textContent = `${shown.length} events`;
  };
  const input = el("input", { type: "search", placeholder: "Filter events", "aria-label": "Filter events", "data-key": `filter ${key}`,
    input: event => { filters.set(key, event.target.value); show(); } });
  input.value = filters.get(key) ?? "";
  show();
  return { show, node: el("div", { class: "stack" }, el("div", { class: "row" }, input, count,
    button("Copy as JSONL", () => copy("events", shown.map(row => JSON.stringify(row)).join("\n")), { class: "quiet push" })), box) };
}

// The user. Without users on the server, each action is available. The server decides again for each request.

let user = null;
export const can = action => !user || user.can.includes(action);
/** The server writes a person as "alice (uid:501)". */
export const is_me = principal => user != null && String(principal).startsWith(`${user.name} (`);
/** Show the name and the sign-out. ui is the answer of /api/ui. */
export function signed_in(ui) {
  user = ui.user ?? null;
  ($("who") ?? $("palette").parentNode).append(...(user ? [el("span", { id: "user", class: "muted" }, `Signed in as ${user.name}`)] : []),
    ...(ui.sign_out ? [button("Sign out", async () => {
      try { await api("/logout", {}); location.assign("/login"); } catch (error) { toast(`You are still signed in: ${error.message}`, { bad: true }); }
    }, { id: "sign-out", class: "quiet" })] : []));
}

// Page frame.

/** The number next to the name of a view. 0 shows nothing. */
export function badge(id, count) {
  const tab = $(`tab-${id}`);
  if (!tab) return;
  tab.querySelector(".count")?.remove();
  if (count) tab.append(el("span", { class: "count" }, count > 99 ? "99+" : count));
}
/** tabs: [{id, label, icon, group, open, of}]. Each id is a section of main. of: this view is one part of a different section, the elements with data-part. */
export function tabs(entries) {
  const side = $("nav"), bar = el("div", { role: "tablist", "aria-label": "Views", ...(side ? { "aria-orientation": "vertical" } : {}) });
  let group = "";
  const pick = (entry, focus, moved = true) => {
    for (const other of entries) {
      const tab = $(`tab-${other.id}`), here = other === entry;
      tab.setAttribute("aria-selected", String(here));
      tab.tabIndex = here ? 0 : -1;
      if (!other.of) $(other.id).hidden = other.id !== (entry.of ?? entry.id);
      if (here && focus) tab.focus();
    }
    for (const part of $(entry.of ?? entry.id).querySelectorAll("[data-part]")) part.hidden = Boolean(entry.of) && !part.dataset.part.split(" ").includes(entry.id);
    $(entry.of ?? entry.id).setAttribute("aria-labelledby", `tab-${entry.id}`);
    if ($("place")) $("place").textContent = entry.label;
    document.querySelector(".side")?.classList.remove("open");
    if (moved) { history.replaceState(null, "", entry === entries[0] ? location.pathname + location.search : `#view/${entry.id}`); scrollTo(0, 0); }
    entry.open?.();
  };
  entries.forEach((entry, index) => {
    if (!entry.of && !$(entry.id)) document.querySelector("main").append(el("section", { id: entry.id }));
    $(entry.of ?? entry.id).setAttribute("role", "tabpanel");
    if (side && entry.group && entry.group !== group) bar.append(el("p", { class: "group", role: "presentation" }, group = entry.group));
    bar.append(el("button", { type: "button", role: "tab", id: `tab-${entry.id}`, title: side ? entry.label : null, "aria-controls": entry.of ?? entry.id, click: () => pick(entry),
      keydown: event => {
        const move = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 1, ArrowUp: -1 }[event.key];
        if (move) event.preventDefault();
        if (move) pick(entries[(index + move + entries.length) % entries.length], true);
      } }, side ? icon(entry.icon) : null, entry.label));
  });
  (side ?? document.querySelector("main")).prepend(bar);
  const wanted = location.hash.match(/^#view\/(.+)$/)?.[1], known = entries.find(entry => entry.id === wanted);
  pick(known ?? entries[0], false, Boolean(known));
  return id => pick(entries.find(entry => entry.id === id));
}

const action = (path, body) => /\/runs$/.test(path) && body?.dry_run === true ? "dry-run" : /\/approvals\/[^/]+$/.test(path) ? "approve" : /\/runs$/.test(path) ? "run" : /\/workflows$/.test(path) ? "create" : path.split("/").pop();
/** Tabs of the panels in the operator file. The list of actions stops a mistake. It does not stop hostile code: see docs/ui-customization.md. */
export const panel_tabs = (panels, base = "/api") => panels.map(panel => ({ id: `panel-${panel.name}`, label: panel.title, icon: panel.name === "studio" ? "studio" : "panel", group: "Build", open: async () => {
  const root = $(`panel-${panel.name}`);
  if (root.started) return;
  root.started = true;
  const limited = (path, body) => {
    if (!path.startsWith("/api/")) throw new Error("a panel can use /api/ only");
    if (body !== undefined && !panel.actions.includes(action(path, body))) throw new Error(`the panel ${panel.name} has no action ${action(path, body)}`);
    return api(path, body);
  };
  try {
    const module = await import(`/ui/plugins/${panel.name}/panel.js`);
    await module.default(root, { api: limited, base, el, button, pill, toast, confirm, commands, actions: panel.actions });
  } catch (error) {
    root.replaceChildren(el("p", { class: "danger" }, `The panel ${panel.name} did not start: ${error.message}`));
  }
} }));

/** j and k go through the rows of the view. Enter opens a row. On a card, Enter goes to its first button, so that one key cannot approve. */
function rows(event) {
  const delta = { j: 1, k: -1 }[event.key], from = document.activeElement;
  if (event.metaKey || event.ctrlKey || event.altKey || document.querySelector("dialog[open]") || from.closest("input, textarea, select, .studio-view")) return;
  if (event.key === "Enter" && from.matches("article[data-row]")) { event.preventDefault(); return from.querySelector("button")?.focus(); }
  if (!delta) return;
  const all = [...document.querySelectorAll("main [data-row]")].filter(item => item.checkVisibility());
  const here = all.findIndex(item => item.contains(from) || !drawer.inert && item.dataset.key === opener);
  all[here < 0 ? 0 : Math.max(0, Math.min(all.length - 1, here + delta))]?.focus();
}
/** Add the shared parts to the page. */
export function mount(commands) {
  items = commands;
  document.body.append(drawer, question, palette, toasts);
  $("palette").addEventListener("click", open_palette);
  $("theme").addEventListener("click", toggle_theme);
  $("menu")?.addEventListener("click", () => { document.querySelector(".side").classList.add("open"); document.querySelector(".side [aria-selected=true]").focus(); });
  document.addEventListener("click", event => { if (!event.target.closest(".side, #menu")) document.querySelector(".side")?.classList.remove("open"); });
  document.addEventListener("keydown", rows);
  document.addEventListener("keydown", event => {
    if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      open_palette();
    } else if (event.key === "Escape" && !question.open && !palette.open) { document.querySelector(".side")?.classList.remove("open"); close_drawer(); }
  });
}
export function link(live) {
  $("link").replaceChildren(el("span", { class: `dot ${live ? "ok pulse" : "danger"}` }), live ? " Live" : " Not connected");
  $("lost").hidden = live;
}
