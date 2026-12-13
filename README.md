<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray</h1>

<p align="center">
  <strong>Recover interrupted tool calls in Python agents</strong><br>
  Python 3.12+ · Standard-library core · <a href="LICENSE">MIT</a> · <a href="https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2">0.1.0b2</a> · Beta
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

Choose one PyPI package for **Beta 2** in a Python 3.12+ virtual environment.

For **Python tools and agents**, install [dawnray-runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/). The core uses only the Python standard library.

```sh
python -m pip install dawnray-runtime==0.1.0b2
```

For **LangChain or LangGraph**, install [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/) directly. Pip installs the matching runtime and both frameworks.

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

[GitHub release files and checksums](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2) · [Offline and source installation](docs/integration.md#installation)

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

The [integration guide](docs/integration.md) covers permissions, [durable storage](docs/sqlite.md) and reconciliation. Keep one active worker per operation. Resume tasks with the same version of Dawnray that saved them.

## Recovery in practice

In the [lost reply experiment](docs/experiment.md), a worker exits immediately after a simulated service commits a comment. Blind replay leaves two comments. Manual lookup and Dawnray each leave one and send the notification with the original comment ID.

![Restarting the worker and recovering the original comment before notifying the reviewer](docs/restart.gif)

[Recover a graph across processes](integrations/langchain/examples/README.md) · [More integrations](community/README.md) · [Roadmap](docs/roadmap.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Release process](RELEASING.md)
