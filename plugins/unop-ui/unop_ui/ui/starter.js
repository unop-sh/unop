// The starter templates and the summary of a plan. A page and a panel give their own api, because a panel has a limited one.
import { button, el, muted, toast } from "/kit.js";

/** The plan in plain English. The server makes the sentences: [{title, lines}]. */
export const summary_card = summary => !summary?.length ? null : el("section", { class: "card summary", "aria-label": "Summary of what this workflow can do" },
  el("h3", {}, "In plain words"), el("dl", {}, summary.flatMap(part => [el("dt", {}, part.title), ...part.lines.map(line => el("dd", {}, line))])));

let forms = 0;  // the first page and a panel can both show this form
/** A form that makes a workflow from a template. done(path) gets the new file. The new version still needs its acceptance in a terminal. */
export function starter({ api, base, done }) {
  const id = `starter-${++forms}`;
  const names = el("div", { class: "cards", role: "radiogroup", "aria-label": "Template" }, muted("Loading"));
  const name = el("input", { id, type: "text", required: true, pattern: "[a-z][a-z0-9]*(-[a-z0-9]+)*", title: "Lowercase letters, digits, and -, for example my-workflow", maxlength: 64, autocomplete: "off", spellcheck: "false",
    placeholder: "my-workflow", "aria-describedby": `${id}-help`, "data-key": "starter-name" });
  const make = el("button", { type: "submit", class: "primary", "data-key": "starter-make" }, "Create");
  const form = el("form", { class: "stack starter", submit: async event => {
    event.preventDefault();
    make.disabled = true;
    try {
      const made = await api(`${base}/workflows`, { template: form.querySelector("input[type=radio]:checked")?.value ?? "minimal", name: name.value });
      toast(`Created ${made.path}. Nothing has run.`);
      name.value = "";
      await done(made.path);
    } catch (error) {
      toast(`That did not work: ${error.message}`, { bad: true });
    } finally { make.disabled = false; }
  } }, names, el("label", { for: id }, "Name"), name,
  el("p", { id: `${id}-help`, class: "muted" }, "Lowercase letters, digits, and -. The files go to a new folder with this name. The addresses are examples: before a real run, change them in the file workflow.py of the folder, or in Studio under Settings."),
  el("div", { class: "row" }, make));
  api("/api/templates").then(found => names.replaceChildren(...found.map((item, index) => el("label", { class: "card" },
    el("span", { class: "row" }, el("input", { type: "radio", name: "template", value: item.name, checked: index === 0, "data-key": `template ${item.name}` }), el("strong", {}, item.name)),
    el("span", { class: "muted" }, item.summary)))), error => names.replaceChildren(el("p", { class: "danger" }, `The templates are not available: ${error.message}`)));
  return form;
}
export const starter_button = open => button("New workflow", open, { "data-key": "new-workflow" });
