<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray</h1>

<p align="center">
  <strong>A Python agent runtime for recoverable tool calls</strong><br>
  Python 3.12+ · Standard-library core · <a href="LICENSE">MIT</a>
</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="#installation">Install</a> ·
  <a href="docs/integration.md">Integration guide</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Dawnray is a lightweight Python runtime that helps agents recover interrupted tool calls after a process restarts. It is particularly useful for external writes that would be costly to repeat. During recovery, Dawnray reuses confirmed results and pauses dependent steps when the outcome of a write is unknown.

Applications can retain their existing scheduler and add recovery to selected tool calls, or use Dawnray to coordinate models, tools and subtasks.

## Recovery model and scope

An external service can complete a write before a [workflow checkpoint](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) records the receipt. Dawnray saves an execution ID before invoking the tool. The application passes the ID to the service. Before integration, check whether the service can identify duplicate requests or retrieve the original receipt by ID. Without either capability, recovery may require manual verification.

A single tool can assign different [recovery policies](docs/integration.md#1-define-operations-and-recovery-policies) to its operations.

- **Block on an unknown outcome** (`block_unknown`) is the default. Another attempt requires confirmation that no earlier request took effect or can take effect later.
- **Safe retry** (`safe_retry`) applies when repeating an operation has no additional effect. If both the original plan and the current policy allow a retry, the engine also checks permissions, remaining time and available attempts.

## Installation

In a fresh Python 3.12+ environment, run one of the following commands from the repository root.

**Core runtime**

```sh
python -m pip install .
```

**Core runtime and the adapter for LangChain and LangGraph**

```sh
python -m pip install . ./integrations/langchain
```

The version on `main` may be ahead of [published releases](https://github.com/Xinbo-Liu/dawnray-runtime/releases). For [PyPI or offline installation](docs/integration.md#published-packages), use the guide for the release you install. The adapter requires the same version of the runtime.

Before upgrading, [finish or reconcile outstanding operations](docs/integration.md#snapshot-format-and-upgrades) with their original packages, journal and checkpoints. Use the new version for new operations.

## Choose an entry point

| Application                                             | Interface                                                    | Scheduling                                                                   |
|---------------------------------------------------------|--------------------------------------------------------------|------------------------------------------------------------------------------|
| Individual operations in an existing Python application | [`ToolExecutor`](docs/execution.md)                          | The application supplies a stable business key and determines call order     |
| Ordered calls with known arguments in LangGraph         | [`DawnrayToolNode`](integrations/langchain/README.md)        | The node executes a batch in order using the existing graph and checkpointer |
| Independent calls in LangChain                          | [`RecoveryMiddleware`](integrations/langchain/middleware.md) | Register the middleware in `create_agent` to retain parallel scheduling      |
| A full agent loop                                       | [`RuntimeEngine`](docs/integration.md)                       | The engine coordinates model calls, tools and subtasks                       |

Recovery across processes requires a [durable journal](docs/sqlite.md). Applications must allow only one active worker per operation. LangGraph workflows also need a persistent checkpointer.

The [graph adapter](integrations/langchain/README.md#operation-identity) isolates receipts by thread by default. Cross-thread recovery requires `identity_mode="business"`, a trusted scope, a stable business key and an authorization callback.

Before the original deadline, an application can [recover a call](docs/execution.md#recover-a-call) using the original identity. After expiry, authorized readers can still retrieve saved receipts. An unresolved write can only be [inspected](docs/execution.md#inspect-an-expired-write). Inspection never resends the request or resumes the workflow.

## Verification and references

Run `python examples/07_lost_reply.py` from the source root to verify recovery offline. The [experiment guide](docs/experiment.md) describes the setup and expected results.

[Recovery diagram](docs/recovery.svg) · [Tool history](docs/sqlite.md#tool-events) · [Cross-process recovery in LangGraph](integrations/langchain/examples/README.md) · [Integration examples](community/README.md)

[Roadmap](docs/roadmap.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Release process](RELEASING.md)
