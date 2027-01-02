# Change the web pages

The pages of `unop-daemon`, `unop-hub`, `unop-studio`, and `unop-site` are HTML, CSS, and JavaScript files. There is no build step. To change a page, put your own
file in a directory. You do not change an installed package.

## Where a file comes from

`unop` uses the first file that exists:

1. your directory `ui_dir`
2. the files of the program
3. the shared files in `unop-ui`

In `~/.config/unop/daemon.toml`, or `hub.toml` for the hub:

```toml
ui_dir = "ui"            # relative to ~/.config/unop
```

A start fails if the directory does not exist, or if a symbolic link in it leaves it. After a change of a file, load the page again.

**These files are public.** Each client that reaches the port can read `ui_dir` before the sign-in, because the sign-in page needs its style. Put no
secret there.

## Change colors, fonts, and distances

Write `ui/theme.css`. Set only the names that you want to change:

```css
:root {
  --accent: light-dark(#7a2e8e, #d9a5e8);      /* light, dark */
  --font-sans: "Inter", system-ui, sans-serif;
  --radius: 2px;
}
```

| Names | Use |
| --- | --- |
| `--bg`, `--surface`, `--surface-raised`, `--border` | Areas and lines |
| `--text`, `--text-muted` | Text |
| `--accent` | Links, focus, and the main button |
| `--ok`, `--warn`, `--danger` | States |
| `--font-sans`, `--font-display`, `--font-mono` | Fonts: text, titles, and code |
| `--space-1`, `-2`, `-3`, `-4`, `-6` | 8, 16, 24, 32, and 48 pixels |
| `--radius`, `--motion` | Corners. Duration and curve of a movement |

The page permits files from its own address only. For a font, put the `.woff2` file in `ui_dir` and name it in `@font-face`. A browser that asks for
less motion gets none.

For the static pages, give the directory at the build:

```bash
unop-site build ./my-workspace --out ./my-site --theme ./my-theme
```

`theme.css` is added to the style. An `index.html`, `style.css`, or `app.js` in that directory replaces the file of `unop-site`.

## Add a library

Put the files of a JavaScript or CSS library in `ui/vendor/`. `unop` downloads nothing: copy the files yourself, and read their license. Then name the files that the main page loads:

```toml
# ~/.config/unop/daemon.toml
ui_dir = "ui"

[ui]
vendor_scripts = ["motion.js", "chart.mjs"]     # ui/vendor/motion.js and ui/vendor/chart.mjs
vendor_styles = ["utilities.css"]
```

| File | How the page loads it |
| --- | --- |
| `.js` in `vendor_scripts` | A classic script with `defer`. A panel finds its global name, for example `window.motion` |
| `.mjs` in `vendor_scripts` | A module |
| `.css` in `vendor_styles` | A style, before the style of the page |
| A module that only a panel uses | Do not name it. The panel writes `import { size } from "/ui/vendor/three/three.module.js"` |

- The start fails if a named file does not exist.
- The files are public: each client that reaches the port can read them without the token. The sign-in page loads none of them.
- A library has all rights of the page, as a panel has. Read the section below about trusted code.
- The page blocks WebAssembly, `eval`, and `<style>` elements that a script adds. A library that needs one of these does not work. A script can set `element.style`.

## Replace a page

A file with the same name replaces the original: `index.html`, `login.html`, `app.js`, or `style.css`. The views are in the element `#nav`. A page without it gets them as tabs. An update of the package then does not change
your copy. Compare the two after each update.

## Add a tab

A panel is one JavaScript file, `panel.js`, that fills an empty tab.

```toml
[ui.panels.slow-runs]
title = "Slow runs"
dir = "panels/slow-runs"        # relative to ~/.config/unop
actions = ["pause"]             # the changes that this panel can ask for. Default: none
```

`~/.config/unop/panels/slow-runs/panel.js`:

```js
export default async function (root, { api, base, el, button }) {
  const runs = await api(`${base}/runs?limit=50`);
  root.append(el("ul", {}, runs.filter(run => run.state === "RUNNING").map(run =>
    el("li", {}, run.workflow, button("Pause", () => api(`${base}/runs/${run.run_id}/pause`, {}))))));
}
```

| Name | Use |
| --- | --- |
| `api(path)`, `api(path, body)` | Read. Change something: `body` makes it a `POST` |
| `base` | The address of the selected workspace in the daemon. In the hub, it is `/api` |
| `el(tag, attributes, ...children)` | Make an element. A text is always text, never HTML |
| `button`, `pill`, `toast`, `confirm` | The parts that the page uses |
| `commands(() => [{ label, hint, run }])` | Add entries to the search (Cmd+K) |
| `actions` | The list from your file, without the actions that the signed-in user cannot do. Hide what is not in it |

`actions` accepts `run`, `dry-run`, `approve`, `steer`, `pause`, `resume`, `settle`, `replay`, `fork`, `rollback`, `kill`, `kill-all`, `rearm`, `edit`, and `create`.

**A panel is trusted code.** It runs in the page with all rights of your sign-in. The list `actions` stops a mistake. It does not stop hostile code:
such code can call the API without the function `api`. Read a panel before you add it, as you read a plugin.

A panel can come from three places:

| Source | Configuration |
| --- | --- |
| Your own directory | `dir = "panels/<name>"` |
| A plugin from Git (`unop plugin add`) | `dir = "plugins/<plugin>/panel"` |
| An installed Python package | No `dir`. The package has the entry point `"ui:<name>"` in the group `unop.plugins`: a function without arguments that returns the directory |

No panel shows until your file names it.

**Change one file of an installed panel.** Put it in `ui_dir` with the same address, for example `ui/plugins/studio/studio.css`. The other files stay those of the package.

**Addresses of its own.** An installed package can answer below `/api/panels/<name>/` in the daemon: the function of the entry point has an attribute `api`, a function
`(workspace, method, call, query, body)` that returns JSON. The server refuses a `POST` if its last word is not in `actions`. With users, a `POST` needs the role `admin`. The hub has no
such addresses of its own. For a workflow of a server, it asks that server.

## The studio

[`unop-studio`](../plugins/unop-studio) is a panel. Start it alone with `unop-studio --root DIRECTORY`, or add it to the daemon:

```toml
[ui.panels.studio]
title = "Studio"
actions = ["dry-run", "edit", "create", "approve"]
```

Both use your `theme.css` and `ui_dir`.

## Keys

| Key | Use |
| --- | --- |
| Cmd+K or Ctrl+K | Search for a run, an approval, a workspace, or an action |
| Escape | Close the details or the search |
| `j`, `k` | The next and the previous row of a list. Enter opens it. At an approval, Enter goes to its buttons and does not approve |
| Arrows | In the sidebar: the next view. In the studio: the next card |

## What does not change

The pages keep these rules with each theme and panel: no file from another server (`Content-Security-Policy`), a check of `Host` and `Origin`, sign-in
for data and panels, and `[REDACTED]` for known secrets.
