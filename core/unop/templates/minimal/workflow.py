# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "minimal"
# ///
"""One step with a mock model. It needs no key and no network."""
from unop import StepContext, Workflow
from unop.defaults.mock_runner import MockAgentRunner

wf = Workflow(runner=MockAgentRunner(output="hello"))


@wf.step("greet")
async def greet(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))


if __name__ == "__main__":
    wf.cli()
