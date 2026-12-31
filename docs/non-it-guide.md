# Documents, spreadsheets, and reports

**Let your AI build a helper for a weekly report, an invoice check, or a brief review. You read what it can do, and click.** You need no server and no code.

## See it in 15 seconds

In the folder of your copy of `unop` ([how to get it](getting-started.md#before-you-start)). It has a mock model, thus it needs no key and sends nothing. The first command
shows the plan: answer `y`.

```bash
uv run unop check examples/01_hello_mock.py --accept
uv run unop run examples/01_hello_mock.py --dry-run
```

For buttons in the browser, use `uv run unop-studio --root examples` ([each click](getting-started.md#try-the-buttons-first)).

## Ask your AI to build yours

1. Put your files into one folder: the procedure as text, and an example of each input. Export a spreadsheet as CSV.
2. Open an assistant that can run commands on your computer in the folder of `unop`, and say one sentence, with your own folder and result:

```text
Build a unop workflow for the folder ~/invoices. I want a one-page report with each invoice above 5000 euros.
```

   It writes the files, checks them, and stops. If a model must read your texts, also say which one: "Use the model NAME on our own server."

3. Paste the first command. Read three parts of the plan. `Connections` shows each server that it can use. `Requests` shows what it can change. If your task only reads
   files, both parts are absent. `Problems` must be absent. Then answer `y`.
4. Paste the second command, open the address, and use **Dry run**, **Run**, and **Approve**. [How unop works](how-unop-works.md) explains each word.

The rest of this page is for you if you want to read or change the file, and for your AI.

## Read files

```python
@wf.step("review")
async def review(ctx) -> Review:
    return await ctx.agent.run(
        "Compare the plan with the limit in the brief. List the risks.",
        context=[ctx.read("brief.md").decode(), ctx.read("budget.csv").decode()], output_type=Review)
```

- `ctx.read` gives the bytes of a file. `.decode()` makes text. Export a spreadsheet as CSV.
- Your AI can read a PDF or a Word file to build the workflow. If the workflow itself must read one in each run, export text first, or let the assistant add a Python package to `dependencies` in the first block.
- Give a file name that changes as a value: `ctx.read(ctx.vars["file"])` and `unop run workflow.py --var file=march.csv`.
  The file must be in the directory of the workflow, or below it.
- The model gets the text that you put in `context`. If you use a cloud model, the text leaves your computer.

## Check the numbers with Python

A model can calculate incorrectly. Let Python calculate, and let the model write the text:

```python
import csv

rows = list(csv.DictReader(ctx.read("budget.csv").decode().splitlines()))
total = sum(int(row["planned_eur"]) for row in rows)
```

## Write a result

```python
file = ctx.output_path("review.md")
file.write_text(text, encoding="utf-8")
```

Each run has its own directory: `outputs/<run_id>/`. A new run does not replace an old result.

## Do it again

| Need | Command |
| --- | --- |
| The same result again, without a model | `unop replay RUN_ID` |
| New input files | `unop run workflow.py` |
| Each weekday, or when a file arrives | The plugin [`unop-cron`](../plugins/unop-cron) |
| Buttons and not commands | The web page of [`unop-daemon`](../plugins/unop-daemon) |
| An overview of all your workflows | [`unop-site`](../plugins/unop-site) |

## When a workflow sends or changes something

`unop` stops and shows the exact request. Approve it only if you know each value. An email or a post cannot be undone. The plan then
shows `IRREVERSIBLE`. To connect a product, give your assistant `unop skills unop-connect`.
