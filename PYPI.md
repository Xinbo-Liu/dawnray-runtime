# Dawnray Runtime

Dawnray records a tool call before dispatch. After a worker restart, reuse a saved receipt, retry a repeatable operation or pause an uncertain write until the service can confirm it.

Python 3.12+ · Standard library only · MIT

## Installation

Choose one command in a fresh Python 3.12+ environment. Replace `VERSION` with a published package version. For the adapter, choose a version available for both packages.

For [Python tools and agents](https://pypi.org/project/dawnray-runtime/), install the runtime and import `dawnray_runtime`.

```sh
python -m pip install "dawnray-runtime==VERSION"
```

For [LangChain or LangGraph](https://pypi.org/project/langchain-dawnray/), install the adapter. Pip resolves the matching runtime and framework dependencies.

```sh
python -m pip install "langchain-dawnray==VERSION"
```

The **Documentation** link on this package page opens the guide for this version, with links to the English and Simplified Chinese integration guides. The matching [GitHub release](https://github.com/Xinbo-Liu/dawnray-runtime/releases) includes the source ZIP, examples and checksums.

## Use an existing tool

The host chooses a durable business key. In this example two deliveries return the same receipt after a single read. In an application, keep the journal on persistent storage and use one active worker per operation.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from dawnray_runtime.execution import ToolExecutor


async def main(directory):
    calls = []

    async def read(reference):
        calls.append(reference)
        return "128 passed"

    for _ in range(2):
        result = await ToolExecutor(Path(directory) / "tools.db").execute(
            scope="acme/review", key="pr-42/tests/commit-7", tool="read_check",
            arguments={"check": "tests"}, invoke=read, recovery="safe_retry",
        )
        print(result)
    assert len(calls) == 1


with TemporaryDirectory() as folder:
    asyncio.run(main(folder))
```

Reuse the same journal, scope, key, tool and arguments to recover an action. Give each intentional repeat a new key. Only one worker may act on that identity at a time. An async `authorize()` callback should check current access to the target and receipt, return `None` on success and raise on denial.

The optional `langchain-dawnray` package works with your graph checkpointer. Choose `DawnrayToolNode` for ordered calls or `RecoveryMiddleware` for independent calls. The default identity includes the thread ID. A handoff to a different thread requires `identity_mode="business"`, a trusted scope, a stable key and an async authorization callback.

## Choosing when to retry

An uncertain call blocks by default. Mark an operation `safe_retry` only if repeating it is safe. The original plan and the current policy must both permit a retry.

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

For a tool registered with these operations, the engine may repeat a read. An unconfirmed write blocks the job with `tool_result_unknown`. With `ToolExecutor`, specify the policy through `recovery` and handle `ToolOutcomeUnknown` on recovery while the operation still has time.

A trusted read-only lookup can return a confirmed receipt, `None` for insufficient evidence or `NotApplied()` when the provider guarantees no prior attempt took effect or can complete later. A missing search result alone cannot establish that guarantee.

A timeout or cancellation can leave a request or journal transaction in progress. Wait for the worker and pending writes to finish, then reload the journal. A saved receipt can still be read with permission after the deadline.

For SQLite journals, use `dawnray_runtime.inspection.read_tool_history` to trace registrations and confirmations across model turns. After expiry, `inspect_expired` can check a pending write with separate read access. Its observation never authorizes a retry or resumes dependent work. The matching source archive includes the local experiment `python examples/07_lost_reply.py`.

## Connecting your application

`RuntimeEngine` runs the agent with your model client, tools, authorization checks and a journal that saves progress. To resume a task, use the same Dawnray version that saved it. Load the latest committed snapshot with `loads_snapshot` and pass it to a new engine. The source distribution includes an integration guide in English and Simplified Chinese.

## Upgrading

Snapshots use format v1. Keep unversioned or unsupported records intact. Finish pending operations with the original packages, journal, checkpoints and identity settings. Switching keys or storage can repeat a write. The **Changelog** link on this package page covers the changes in this version.
