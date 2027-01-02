// The tab "Sessions" of the daemon page and the hub page: who is signed in, from which computer, and the buttons that end it at once.
import { $, api, button, can, confirm, draw, el, muted, toast, when } from "/kit.js";

const END = "/api/sessions";
const plural = count => `${count} session${count === 1 ? "" : "s"} ended.`;
let rows = [], me = "admin";

/** ask: the title, the text, and the button of the question. here: the session of this page ends too. */
async function end(target, ask, request, here) {
  if (!await confirm(...ask)) return;
  target.disabled = true;
  try {
    const { revoked } = await request();
    if (here) return location.assign("/login");
    toast(plural(revoked));
    await read();
  } catch (error) { toast(`The server did not confirm it: ${error.message}`, { bad: true }); }
  target.disabled = false;
}

const card = item => el("article", { class: "card" },
  el("h3", {}, item.label, item.current ? el("span", { class: "ok" }, " This browser") : null),
  el("p", { class: "muted" }, item.kind === "browser" ? "Browser " : "Laptop (unop-remote) ", el("code", {}, item.session_id)),
  el("p", {}, `Last seen ${when(item.last_seen_at)}`, el("br"), `Ends ${when(item.expires_at)}`),
  el("div", { class: "row" }, button("Disconnect", event => end(event.currentTarget, [`Disconnect ${item.label}?`,
    item.current ? "You sign out of this page." : "Its next request is refused. Runs that it started continue.", "Disconnect"],
  () => api(`${END}/${encodeURIComponent(item.session_id)}`, undefined, "DELETE"), item.current),
  { "data-key": `end ${item.session_id}`, "aria-label": `Disconnect ${item.label} of ${item.user}` })));

function group([user, items]) {
  const mine = user === me;
  return el("section", { class: "stack", "aria-label": `Sessions of ${user}` },
    el("div", { class: "row spread" }, el("h3", {}, mine ? `${user} (you)` : user, el("span", { class: "muted" }, ` ${items[0].roles.join(", ")}`)),
      can("revoke-user") ? button(`Disconnect all of ${user}`, event => end(event.currentTarget, [`Disconnect all sessions of ${user}?`,
        `Each laptop and each browser of ${user} is refused at its next request.${mine ? " This page too." : ""}\nThe token or the organization account of ${user} stays valid: to keep this person out, remove that too.`, "Disconnect all"],
      () => api(`${END}/revoke-user/${encodeURIComponent(user)}`, {}), items.some(item => item.current)), { "data-key": `end-user ${user}` }) : null),
    el("div", { class: "cards" }, items.map(card)));
}

async function read() {
  const now = Date.now() / 1000;
  rows = (await api(END)).filter(item => !item.revoked_at && item.expires_at > now);
  draw("sessions-list", rows, () => rows.length ? [...Map.groupBy(rows, item => item.user)].sort(([a], [b]) => (b === me) - (a === me) || a.localeCompare(b)).map(group)
    : [muted("No session is active.")]);
}
const update = () => read().catch(error => toast(`Cannot read the sessions: ${error.message}`, { bad: true }));

/** The entry for tabs(). None: this server keeps no list. */
export function sessions_tab(ui) {
  if (!ui.sessions) return [];
  me = ui.user?.name ?? "admin";
  document.querySelector("main").append(el("section", { id: "sessions", hidden: true }, el("section", { "aria-labelledby": "sessions-title" },
    el("div", { class: "row spread" }, el("h2", { id: "sessions-title", tabindex: -1 }, "Active remote sessions"),
      can("revoke-all") ? button("Disconnect everyone", event => end(event.currentTarget, ["Disconnect everyone?",
        "Each laptop and each browser of all users is refused at its next request. You sign out of this page too.\nTokens and organization accounts stay valid. The token of this server lets you in again.", "Disconnect everyone"],
      () => api(`${END}/revoke-all`, {}), true), { id: "revoke-all", class: "danger" }) : null),
    muted(can("revoke-all") ? "Each laptop and each browser that is signed in to this server." : "Your laptops and browsers that are signed in to this server. If you do not know one, disconnect it."),
    el("div", { id: "sessions-list", class: "stack" }, muted("Loading")))));
  setInterval(() => { if (!$("sessions").hidden && !document.hidden) read().catch(() => {}); }, 5000);
  return [{ id: "sessions", label: "Remote sessions", icon: "laptop", group: "Fleet", open: update }];
}
