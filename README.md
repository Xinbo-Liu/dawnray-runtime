<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray</h1>

<p align="center">
  <strong>A Python runtime for agents that resume interrupted tasks</strong><br>
  Python 3.12+ · Standard library only · <a href="LICENSE">MIT</a> · Beta
</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/integration.md">Integration guide</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Dawnray lets an agent pick up where it left off after a service restart. The model chooses the tools to call. Dawnray runs them in order, saves each result and sends the results back to the model.

## Where does the agent pick up?

A model can request several actions in a single turn. Dawnray saves the requests in order. It records each call just before it starts and saves the result when the tool returns.

On restart, your application loads the saved progress. If the worker stopped between calls, Dawnray reuses the results it already has and continues with the next call.

![Dawnray reuses saved results, stops by default at a call with an unknown outcome and leaves later calls pending.](docs/recovery.svg)

If the worker stopped during a call, **the tool may have succeeded before the worker could save the result.**

A code review agent can safely read a CI check again. If the agent was posting a comment on a pull request, retrying could leave two copies of the same comment.

By default, Dawnray marks the task as blocked so your application can check what happened. For operations that are safe to repeat, you can allow a retry during recovery. Once the retry succeeds, Dawnray continues with the next call.

## When to choose Dawnray

[LangChain](https://docs.langchain.com/oss/python/langchain/agents) lets you track calls and control retries with [tool middleware](https://docs.langchain.com/oss/python/langchain/middleware/custom). [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence) can resume a workflow from a checkpoint and apply [retry policies to individual nodes](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency).

Dawnray is useful when several agents share tools. You define recovery **once per operation**, right on the tool. Every agent follows the same rules, even when the model picks a different set of tools or calls them in a different order.

## Integration

Download the wheel from GitHub Releases and install it with `python -m pip install PATH_TO_WHEEL`, replacing `PATH_TO_WHEEL` with the downloaded file. To install from source, run `python -m pip install .` from the source root.

Use `ToolOperation` to set separate policies for reading a check and posting its summary.

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

The [integration guide](docs/integration.md) covers model and tool adapters, permissions and saving progress. To resume a task, load the latest committed snapshot with the same version of Dawnray that saved it.

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Release process](RELEASING.md)
