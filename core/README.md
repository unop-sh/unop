# unop

A file-first, unopinionated workflow runtime. One Python file is a complete workflow. `unop` shows what the workflow can do, asks before it changes
something, records each call, and can replay or undo the run.

```bash
unop init hello.py
```

```bash
unop run hello.py
```

The first file uses a mock model. It needs no key. `unop init --list-templates` shows more first files. `unop docs` has a short text for each topic, and `unop --help` lists the commands.

This package needs Python 3.12 or later and `pydantic`. It contains no SDK of a vendor. Models, connections, approvals, and pages are independent packages
with the name `unop-<name>`, and all of them are optional.

`unop` is not a sandbox. A workflow is Python code with your user rights. Read the plan and the code before you accept them.
