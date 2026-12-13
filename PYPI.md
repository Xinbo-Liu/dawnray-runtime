# Dawnray Runtime

Dawnray records a tool call before dispatch. After a worker restart, reuse a saved receipt, retry a repeatable operation or pause an uncertain write until the service can confirm it.

Python 3.12+ · Standard library only · MIT · Beta

## Installation

Install [Dawnray Runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) in a Python 3.12+ virtual environment. The import name is `dawnray_runtime`.

```sh
python -m pip install dawnray-runtime==0.1.0b2
```

For LangChain or LangGraph, install [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/) instead. Pip installs the matching runtime and framework dependencies.

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

[Current integration guide](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/docs/integration.md) · [简体中文](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/docs/integration.zh-CN.md) · [Beta 2 release files](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2)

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

For a new business action choose a new key. Use the same scope, key, tool and arguments when recovering an unfinished action. Supply an async `authorize` callback to check current access and enforce permissions on the resource.

The optional `langchain-dawnray` package lets existing graphs keep their checkpointer. Choose `DawnrayToolNode` for ordered calls or `RecoveryMiddleware` for independent calls.

## Choosing when to retry

If a call started but its result is unknown, Dawnray stops by default. You can allow retries for specific operations. Every agent that uses the tool follows those rules.

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

With these settings, Dawnray can read a check again. If the worker lost the reply after posting a summary, Dawnray stops the job with `tool_result_unknown` so the application can check whether the comment appeared.

If an uncertain write blocks, a trusted read-only callback can return the original receipt or leave the action unresolved. A missing search result alone cannot prove a write never happened. Third-party integrations are optional. The core package has no runtime dependencies outside Python.

## Connecting your application

`RuntimeEngine` runs the agent with your model client, tools, authorization checks and a journal that saves progress. To resume a task, use the same Dawnray version that saved it. Load the latest committed snapshot with `loads_snapshot` and pass it to a new engine. The source distribution includes an integration guide in English and Simplified Chinese.

## Versions

Beta 2 (`0.1.0b2`) is the first Dawnray release on PyPI. See the [changelog](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/CHANGELOG.md) for snapshot and journal changes before upgrading.
