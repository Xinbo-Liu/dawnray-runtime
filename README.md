<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray</h1>

<p align="center">
  <strong>Recover interrupted tool calls in Python agents</strong><br>
  Python 3.12+ · Standard-library core · <a href="LICENSE">MIT</a> · Beta
</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/integration.md">Integration guide</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Dawnray records tool calls in Python agents. When a worker restarts, it reuses confirmed results, retries reads you have marked safe and pauses dependent calls while a write remains unconfirmed.

Consider a code review agent that posts a comment and sends the reviewer a link. The service saves the comment, but the worker exits before receiving its ID. The next worker knows where the workflow stopped. To send the right link, it still needs to find that comment.

## How tool recovery fits into a workflow

[LangGraph checkpoints](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) track progress through the graph. An external service can finish a write before the graph records the reply. Dawnray saves an operation ID before dispatch so your application can use the same ID to look up the result after a restart.

When the service confirms the write, Dawnray saves the original comment ID and the workflow can send the link. A new attempt is allowed only if the service confirms that no earlier request took effect or can take effect later. If the outcome is still unknown, the notification waits.

![Reuse confirmed results and wait for evidence before proceeding](docs/recovery.svg)

## Choose an entry point

| Application                               | Where to integrate                                                                                           |
|-------------------------------------------|--------------------------------------------------------------------------------------------------------------|
| Existing Python tools                     | Give the operation a durable business key with [ToolExecutor](docs/execution.md)                             |
| Ordered calls in LangGraph                | Use [DawnrayToolNode](integrations/langchain/README.md) with your graph and checkpointer                     |
| Independent calls in LangChain            | Add [RecoveryMiddleware](integrations/langchain/middleware.md) to `create_agent` to keep parallel scheduling |
| An agent that needs a full execution loop | Run your model, tools and subtasks with [RuntimeEngine](docs/integration.md)                                 |

A single tool can use different recovery policies for reads and writes.

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

## Installation

Use Python 3.12 or later. From the repository root, run `python -m pip install .` for the core package or `python -m pip install . ./integrations/langchain` for LangChain and LangGraph support.

The [integration guide](docs/integration.md) covers permissions, [durable storage](docs/sqlite.md) and reconciliation. Keep one active worker per operation. Resume tasks with the same version of Dawnray that saved them.

## Recovery in practice

In the [lost reply experiment](docs/experiment.md), a worker exits immediately after a simulated service commits a comment. Blind replay leaves two comments. Manual lookup and Dawnray each leave one and send the notification with the original comment ID.

![Restarting the worker and recovering the original comment before notifying the reviewer](docs/restart.gif)

[Recover a graph across processes](integrations/langchain/examples/README.md) · [More integrations](community/README.md) · [Roadmap](docs/roadmap.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Release process](RELEASING.md)
