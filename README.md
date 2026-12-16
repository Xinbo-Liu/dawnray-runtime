<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray</h1>

<p align="center">
  <strong>Recover interrupted tool calls in Python agents</strong><br>
  Python 3.12+ · Standard-library core · <a href="LICENSE">MIT</a>
</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="#installation">Install</a> ·
  <a href="docs/integration.md">Integration guide</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Dawnray records tool calls in Python agents. When a worker restarts, it reuses confirmed results, retries reads you have marked safe and pauses dependent calls while a write remains unconfirmed.

A code review agent posts a comment, then sends the reviewer a link. The service saves the comment, but the worker exits before receiving its ID. On restart, how can the agent find the original comment and send the link without posting twice?

## How tool recovery fits into a workflow

[LangGraph checkpoints](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) track progress through the graph. An external service can finish a write before the graph records the reply. Dawnray saves an operation ID before dispatch so your application can use the same ID to look up the result after a restart.

When the service confirms the write, Dawnray saves the original comment ID and the workflow can send the link. A new attempt is allowed only if the service confirms that no earlier request took effect or can take effect later. If the outcome is still unknown, the notification waits.

![Reuse confirmed results and wait for evidence before proceeding](docs/recovery.svg)

## Installation

Use a fresh Python 3.12+ environment. From the repository root, choose the command for your application.

**Python tools and agents** use the standard-library runtime.

```sh
python -m pip install .
```

**LangChain and LangGraph** use the adapter and matching runtime.

```sh
python -m pip install . ./integrations/langchain
```

For a published version, see [PyPI and offline installation](docs/integration.md#installation). Before switching versions, [finish outstanding operations](docs/integration.md#snapshot-format-and-upgrades) with the packages, journal and checkpoints that recorded them.

## Verify recovery after a lost reply

Run this command from the root of the matching checkout or extracted source distribution. The example uses temporary local files and needs neither model credentials nor access to GitHub. The wheel alone does not include the script.

```sh
python examples/07_lost_reply.py
```

`Worker exits before reply` is the expected interruption. The parent restarts the worker automatically. Blind replay leaves two comments. Manual lookup and Dawnray each leave one and notify once about the original ID. At `Outcome unknown`, Dawnray should still show zero notifications.

[Compare service records](docs/experiment.md) · [Run a single operation with just the wheel](docs/execution.md)

![Restarting the worker and recovering the original comment before notifying the reviewer](docs/restart.gif)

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

Keep one active worker per operation. The [graph adapter](integrations/langchain/README.md#operation-identity) scopes receipts to a thread by default. Use `identity_mode="business"` with a trusted scope, a stable key and an authorization callback to hand an operation to another thread. See the [integration guide](docs/integration.md) for permissions, [durable storage](docs/sqlite.md) and reconciliation.

If you lose the reply to a write, use the same operation identity to [recover the call](docs/execution.md#recover-a-call) before the deadline. If the outcome is still unknown when the deadline passes, [inspect the pending write](docs/execution.md#inspect-an-expired-write). This read-only check never resends the request or resumes the workflow. For troubleshooting, [view the tool history](docs/sqlite.md#tool-events).

[Recover a graph across processes](integrations/langchain/examples/README.md) · [More integrations](community/README.md) · [Roadmap](docs/roadmap.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Release process](RELEASING.md)
