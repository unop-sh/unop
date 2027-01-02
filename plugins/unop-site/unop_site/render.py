"""Write the pages as Markdown and as HTML. Each text from the workspace is escaped. The pages load nothing from a network."""

import base64
import hashlib
import re
import shlex
from collections.abc import Callable, Sequence
from html import escape
from typing import Any, NamedTuple

from unop import routes
from unop_ui.assets import AssetError, Assets
from unop_ui.words import summary

from .reader import Flow, Page

type Rows = list[list[str]]
type Section = tuple[str, str, list[str], Rows]  # title, note, column names, rows of code cells

GATES = {"ask": "ask first", "allow": "no question", "deny": "refused", "unknown": "known only at run time"}


class Shell(NamedTuple):
    """The files of the look. Each page contains them, so each page is one file."""

    template: str
    style: str
    theme: str  # script in <head>: the saved theme
    script: str
    site: str = ""


def shell(assets: Assets, site: str) -> Shell:
    text = {name: assets.read(name).data.decode() for name in ("index.html", "tokens.css", "theme.css", "theme.js", "app.js")}
    style = "\n".join([text["tokens.css"], *assets.all("style.css"), text["theme.css"]])
    for name, value in {"a style file": style, "theme.js": text["theme.js"], "app.js": text["app.js"]}.items():
        if re.search(r"</(style|script)|<!--", value, re.I):
            raise AssetError(f"{name} must not contain </style, </script, or <!--")
    return Shell(text["index.html"], style, text["theme.js"], text["app.js"], site)


def _label(node: Any) -> str:
    return str(node.label) + (" (asks first)" if node.gate == "ask" else " (subflow)" if node.kind == "subflow" else "")


def mermaid(flow: Flow) -> str:
    def text(value: str) -> str:  # Mermaid entity codes: the text cannot end a label or start a directive
        return re.sub(r"[^\w .,=<>()-]|[<>]", lambda match: f"#{ord(match[0])};", value)

    shapes: dict[str, tuple[str, str]] = {"start": ("([", "])"), "end": ("([", "])"), "subflow": ("[[", "]]"), "step": ("[", "]")}
    lines = ["flowchart TD"]
    for node in flow.nodes:
        left, right = shapes[node.kind]
        lines.append(f'  {node.key}_{left}"{text(_label(node))}"{right}')
    lines += [f"  {source}_ -->" + (f'|"{text(words)}"|' if words else "") + f" {target}_" for source, target, words in flow.edges]
    return "\n".join(lines)


def svg(flow: Flow) -> str:
    """The same diagram as one column. An edge that goes past a node is on the right side.

    shortcut: long edges can cross. For a large flow, use the Mermaid text.
    """
    width, height, gap = 300, 38, 34
    top = {node.key: index * (height + gap) + 4 for index, node in enumerate(flow.nodes)}
    place = {node.key: index for index, node in enumerate(flow.nodes)}
    parts, lane = [], 0
    for source, target, words in flow.edges:
        if place[target] == place[source] + 1:
            y = top[source] + height
            parts.append(f'<path d="M{width / 2} {y}V{y + gap - 2}" marker-end="url(#arrow)"/>')
            if words:
                parts.append(f'<text class="label" x="{width / 2 + 8}" y="{y + gap / 2 + 4}">{escape(words)}</text>')
        else:
            lane += 1
            start, end, x = top[source] + height / 2 + 6, top[target] + height / 2 - 6, width + 24 * lane
            parts.append(f'<path d="M{width} {start}H{x}V{end}H{width + 2}" marker-end="url(#arrow)"/>')
            if words:
                parts.append(f'<text class="label" x="{x + 6}" y="{start + 14}">{escape(words)}</text>')
    for node in flow.nodes:
        corner = 19 if node.kind in ("start", "end") else 5
        shown = _label(node)
        shown = shown if len(shown) <= 40 else shown[:39] + "…"
        parts.append(f'<g class="{node.kind} {escape(node.gate)}"><rect x="1" y="{top[node.key]}" width="{width - 2}" height="{height}" rx="{corner}"/>'
                     f'<text x="{width / 2}" y="{top[node.key] + 24}" text-anchor="middle">{escape(shown)}</text></g>')
    words = "; ".join(f"{_label(flow.nodes[place[a]])} to {_label(flow.nodes[place[b]])}" + (f" if {c}" if c else "") for a, b, c in flow.edges)
    longest = max((len(words_) for _, _, words_ in flow.edges), default=0)
    total = width + 24 * lane + (longest * 7 + 16 if lane else 4)
    return (f'<svg role="img" aria-label="{escape(words)}" viewBox="0 0 {total} {len(flow.nodes) * (height + gap)}" width="{total}">'
            '<defs><marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" orient="auto">'
            f'<path d="M0 0L8 4L0 8z"/></marker></defs>{"".join(parts)}</svg>')


def _undo(row: Any, handlers: Sequence[str] = ()) -> str:
    if row.get("in") in handlers:
        return "is an undo action"
    return str(row["undo"]) if row["undo"] else "cannot be undone" if row.get("irreversible") else "-"


def sections(built: Any, prefix: str = "") -> list[Section]:
    """The authority tables of one plan and of its subflows."""
    folder = built["folder"]
    found: list[Section] = [
        ("Connections", "All other origins, methods, and paths are refused.", ["Name", "Origin", "Methods", "Paths", "Secret reference"],
         [[name, str(c.get("base_url", "")), " ".join(c.get("methods", [])), " ".join(c.get("paths", [])), (c.get("secret_ref") or "-") + (f" in {c['secret_header']}" if c.get("secret_header") else "")
          + "".join(f", {key}: {value}" for key, value in (c.get("headers") or {}).items())]
          for name, c in built["connections"].items()]),
        ("Requests", "", ["Function", "Request", "Approval", "Undo"],
         [[r["in"], f"{r['op']} {r['target']}", GATES[r["gate"]], _undo(r, built["undo_functions"])] for r in built["requests"]]),
        ("Approvals that the workflow asks for", "The text is from the workflow author. A grant permits no request.", ["Function", "Question", "Added driver"],
         [[a["in"], a["reason"], a["driver"] or "-"] for a in built["approvals"]]),
        ("Agent tools", "The model can call only these tools.", ["Tool", "Risk", "Approval", "Undo"],
         [[t["tool"], t["risk"], GATES[t["gate"]], _undo(t)] for t in built["tools"]]),
        ("Hooks", "", ["Event", "Match", "Action", "File"], [[h["on"], str(h["match"]), h["action"] if isinstance(h["action"], str) else shlex.join(
            map(str, h["action"])), h["source"]] for h in built["hooks"]]),
        ("Routes", "The first route that matches selects the next step.", ["Route"],
         [[routes.text(route)] for route in built["routes"]]),
        ("Plugins", "Of a URL, only the origin is shown.", ["Type", "Name", "Settings"],
         [[p["seam"], p["name"], " ".join(f"{key}={value}" for key, value in p["settings"].items()) or "-"] for p in built["plugins"]]),
        ("Agent folder", "", ["Type", "Items"],
         [[key, ", ".join(map(str, folder[key]))] for key in ("rules", "skills", "agents", "commands", "mcp", "unused") if folder[key]]),
    ]
    result = [(prefix + title, note, names, rows) for title, note, names, rows in found if rows]
    for name, inner in built["subflows"].items():
        result += sections(inner, f"{prefix}Subflow {name}: ")
    return result


def coverage(built: Any) -> tuple[int, int]:
    """The mutations with an undo handler, and all mutations. An undo handler itself does not count."""
    rows = [row for row in [*built["requests"], *built["tools"]]
            if row.get("in") not in built["undo_functions"] and (row["undo"] or row.get("irreversible") or row.get("risk") == "mutate")]
    inner = [coverage(item) for item in built["subflows"].values()]
    return sum(bool(row["undo"]) for row in rows) + sum(a for a, _ in inner), len(rows) + sum(b for _, b in inner)


def commands(page: Page) -> list[tuple[str, str]]:
    file = shlex.quote(page.path)
    return [("Read the plan. It does not execute the workflow", f"unop check {file}"), ("Run", f"unop run {file}"),
            ("Run, with a JSON result", f"unop run {file} --json"), ("Run again from the saved results", "unop replay RUN_ID"),
            ("Undo the changes of a run", "unop rollback RUN_ID"), ("Export the events of a run", "unop logs RUN_ID --jsonl")]


def _origins(built: Any) -> set[str]:
    return {str(c.get("base_url", "")) for c in built["connections"].values()} | {origin for item in built["subflows"].values() for origin in _origins(item)}


def _gates(built: Any) -> int:
    return sum(row["gate"] == "ask" for row in [*built["requests"], *built["tools"]]) + len(built["approvals"]) + sum(map(_gates, built["subflows"].values()))


def _status(page: Page) -> str:
    return "cannot be read" if page.error else "has problems" if page.plan["problems"] else "ready"


def _facts(page: Page) -> list[str]:
    if page.error:
        return ["-", "-", "-", "-"]
    done, total = coverage(page.plan)
    return [str(len(page.plan["steps"])), str(_gates(page.plan)), f"{done} of {total}" if total else "-", " ".join(sorted(_origins(page.plan))) or "-"]


INDEX = ["Workflow", "File", "Status", "Steps", "Approvals", "Undo", "Origins"]


def _cell(text: str) -> str:
    """One code cell of a Markdown table."""
    text = re.sub(r"\s+", " ", text).replace("|", "\\|")
    return text if text == "-" else f"`{text.replace('`', chr(39))}`"


def _plain(text: str) -> str:
    return re.sub(r"([\\`*_\[\]#|!~])", r"\\\1", escape(re.sub(r"\s+", " ", text), quote=False))


def _table(names: Sequence[str], rows: Rows, cell: Callable[[str], str] = _cell) -> list[str]:
    return ["", "| " + " | ".join(names) + " |", "|" + " --- |" * len(names), *("| " + " | ".join(map(cell, row)) + " |" for row in rows)]


def _notes(page: Page) -> list[str]:
    exact = "" if page.flow.exact else "The code of `main` decides the order. This diagram shows the calls in the order of the source."
    return [text for text in (exact, "The approval column uses the operator policy of the computer that made this page.") if text]


def index_markdown(title: str, pages: Sequence[Page]) -> str:
    lines = [f"# {_plain(title)}", "", f"{len(pages)} workflows. Generated by `unop-site`. It did not execute workflow code."]
    lines += ["", "| " + " | ".join(INDEX) + " |", "|" + " --- |" * len(INDEX)]
    lines += [f"| [{_plain(page.name)}]({page.slug}.md) | " + " | ".join(map(_cell, [page.path, _status(page), *_facts(page)])) + " |" for page in pages]
    return "\n".join(lines) + "\n"


def page_markdown(page: Page, slugs: dict[str, str]) -> str:
    lines = [f"# {_plain(page.name)}", "", f"[All workflows](index.md). File: {_cell(page.path)}"]
    if page.error:
        return "\n".join([*lines, "", f"This workflow cannot be read: {_plain(page.error)}"]) + "\n"
    if page.summary:
        lines += ["", _plain(page.summary)]
    built = page.plan
    lines += [f"- Problem: {_plain(str(text))}" if i else f"\n- Problem: {_plain(str(text))}" for i, text in enumerate(built["problems"])]
    lines += ["", "## Flow", "", "```mermaid", mermaid(page.flow), "```", *(line for note in _notes(page) for line in ("", note))]
    lines += ["", "## In plain words"]
    for part in summary(built):
        lines += ["", f"**{_plain(part['title'])}**", "", *(f"- {_plain(line)}" for line in part["lines"])]
    for title, note, names, rows in sections(built):
        lines += ["", f"## {_plain(title)}", *(["", note] if note else []), *_table(names, rows)]
    lines += ["", "## Commands", "", "Run these in the workspace directory.", "", "```bash"]
    lines += [line for words, command in commands(page) for line in (f"# {words}", command)] + ["```"]
    lines += ["", "## Version", *_table(["Item", "Value"], _version(page))]
    links = [f"[{_plain(path)}]({slugs[path]}.md)" for path in [*page.uses.values(), *page.used_by] if path in slugs]
    lines += ["", "Related: " + ", ".join(links)] if links else []
    lines += [f"- Warning: {_plain(str(text))}" if i else f"\n- Warning: {_plain(str(text))}" for i, text in enumerate(built["warnings"])]
    return "\n".join(lines) + "\n"


def _version(page: Page) -> Rows:
    return [row for row in (["Code digest", page.plan["code_digest"]], ["Manifest digest", page.plan["manifest_digest"]],
                            ["Runner and model", " ".join(page.models)], ["Variables", ", ".join(page.variables)]) if row[1]]


def _hash(text: str) -> str:
    """Each page is one file. The browser runs only this style and this script."""
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


def _html(look: Shell, title: str, body: str) -> str:
    policy = (f"default-src 'none'; style-src {_hash(look.style)}; script-src {_hash(look.theme)} {_hash(look.script)};"
              " base-uri 'none'; form-action 'none'")
    values = {"policy": policy, "title": escape(title), "site": escape(look.site), "style": look.style, "theme": look.theme, "script": look.script, "body": body}
    return re.sub(r"\{\{(" + "|".join(values) + r")\}\}", lambda match: values[match[1]], look.template)  # one pass: a value is not read again


def _html_table(names: Sequence[str], rows: Rows) -> str:
    head = "".join(f'<th scope="col">{name}</th>' for name in names)
    body = "".join("<tr>" + "".join(f"<td>{'-' if cell == '-' else f'<code>{escape(cell)}</code>'}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def index_html(look: Shell, title: str, pages: Sequence[Page]) -> str:
    rows = []
    for page in pages:
        facts = [page.path, _status(page), *_facts(page)]
        text = " ".join([page.name, page.summary, *facts, *map(str, page.plan["steps"] if page.plan else ())]).lower()
        rows.append(f'<tr data-text="{escape(text)}"><td><a href="{page.slug}.html">{escape(page.name)}</a><br><span class="muted">'
                    f'{escape(page.summary.partition(chr(10))[0])}</span></td>' + "".join(f"<td>{escape(fact)}</td>" for fact in facts) + "</tr>")
    head = "".join(f'<th scope="col">{name}</th>' for name in INDEX)
    return _html(look, title, f'<h1>{escape(title)}</h1>\n<p class="muted">Generated by unop-site. It did not execute workflow code.</p>\n'
                 '<label for="filter">Search the workflows</label>\n<input id="filter" type="search" autocomplete="off">\n'
                 f'<p id="count" class="muted" role="status">{len(pages)} of {len(pages)} workflows</p>\n'
                 f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>\n{chr(10).join(rows)}\n</tbody></table></div>')


def page_html(look: Shell, page: Page, slugs: dict[str, str]) -> str:
    parts = [f'<p><a href="index.html">All workflows</a></p>\n<h1>{escape(page.name)}</h1>\n<p><code>{escape(page.path)}</code></p>']
    if page.error:
        return _html(look, page.name, "\n".join([*parts, f'<p class="danger">This workflow cannot be read: {escape(page.error)}</p>']))
    built = page.plan
    parts += [f"<p>{escape(page.summary)}</p>"] if page.summary else []
    parts += [f'<p class="danger">Problem: {escape(str(text))}</p>' for text in built["problems"]]
    parts += [f'<h2>Flow</h2>\n<div class="scroll">{svg(page.flow)}</div>', *(f'<p class="muted">{escape(note.replace("`", ""))}</p>' for note in _notes(page)),
              f'<details><summary>Mermaid text</summary><pre class="mermaid">{escape(mermaid(page.flow))}</pre></details>']
    words = "".join(f"<dt>{escape(part['title'])}</dt>" + "".join(f"<dd>{escape(line)}</dd>" for line in part["lines"]) for part in summary(built))
    parts.append(f'<h2>In plain words</h2>\n<div class="summary"><dl>{words}</dl></div>')
    for title, note, names, rows in sections(built):
        parts.append(f"<h2>{escape(title)}</h2>\n" + (f'<p class="muted">{escape(note)}</p>\n' if note else "") + _html_table(names, rows))
    parts.append("<h2>Commands</h2>\n<p>Run these in the workspace directory.</p>")
    parts += [f"<p>{escape(words)}</p>\n<pre><code>{escape(command)}</code></pre>" for words, command in commands(page)]
    parts.append("<h2>Version</h2>\n" + _html_table(["Item", "Value"], _version(page)))
    links = [f'<a href="{slugs[path]}.html">{escape(path)}</a>' for path in [*page.uses.values(), *page.used_by] if path in slugs]
    parts += ["<p>Related: " + ", ".join(links) + "</p>"] if links else []
    parts += ["<h2>Warnings</h2>\n<ul>" + "".join(f"<li>{escape(str(text))}</li>" for text in built["warnings"]) + "</ul>"] if built["warnings"] else []
    return _html(look, page.name, "\n".join(parts))
