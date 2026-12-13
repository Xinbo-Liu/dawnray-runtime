# Integrating Dawnray

[Overview](../README.md) · [简体中文](integration.zh-CN.md)

How many tests passed on this pull request (PR)? Give an agent read-only access to the CI checks so it can answer that question. Then see how to resume the task after a restart.

## Installation

Use a virtual environment with Python 3.12 or later. The code in this guide uses only the [core runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/). Install Beta 2 from PyPI and import it as `dawnray_runtime`.

```sh
python -m pip install dawnray-runtime==0.1.0b2
```

For an existing LangChain agent or LangGraph graph, install [the adapter](https://pypi.org/project/langchain-dawnray/0.1.0b2/) instead. It includes the matching runtime as a dependency. Import the [node](../integrations/langchain/README.md) from `langchain_dawnray` and the [middleware](../integrations/langchain/middleware.md) from `langchain_dawnray.middleware`.

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

### Offline installation

Download the core wheel and `SHA256SUMS.txt` from the [Beta 2 release](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2). Compare the wheel's SHA-256 digest with its entry in the file, then run this command in the download directory.

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-0.1.0b2-py3-none-any.whl
```

For an offline **LangChain or LangGraph** installation, prepare a directory of wheels on a connected machine with the same operating system, architecture and Python version as the target. Use a new directory so it contains only the selected packages and their dependencies.

```sh
python -m pip download --only-binary=:all: --dest ./wheelhouse langchain-dawnray==0.1.0b2
```

Copy the entire `wheelhouse` directory to the target. Check the two Dawnray wheels against `SHA256SUMS.txt` and `LANGCHAIN-SHA256SUMS.txt` from the same release. From the parent of `wheelhouse`, run the following command.

```sh
python -m pip install --no-index --find-links ./wheelhouse langchain-dawnray==0.1.0b2
```

### From source

The [source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) contains the scripts and tests referenced below. Extract it and open the directory containing `pyproject.toml`. To build the core locally, run `python -m pip install .` there. To build both packages, run `python -m pip install . ./integrations/langchain`. Both builds require `setuptools>=77`. Pip may download the build tools and any framework dependencies.

Resume unfinished tasks with the version that saved their snapshots. Start new tasks on the upgraded version.

## Connect a code review tool

Put the next three Python blocks in one file, in order. The scripted model and CI results are local, so the program runs offline.

### 1. Define operations and recovery policies

The `pull_request` tool can read a CI check (`read_check`) or post its summary as a comment on the pull request (`post_summary`).

A read can safely run again. A comment might already be visible even if the response was lost, so posting uses the default `block_unknown` policy.

```python
import asyncio
import json

from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.local import AllowAllAccess, LocalTools, MemoryJournal, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelMessage, ModelTurn, ToolCall
from dawnray_runtime.state import ToolResult
from dawnray_runtime.tool_catalog import ToolOperation, define_tool

checks = {"lint": "5,000 files checked", "tests": "128 passed", "build": "wheel built"}
operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
review = define_tool(
    tool_ref="pull_request",
    description="Read a CI check or post its summary as a pull request comment.",
    selector="action",
    operations=operations,
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": [op.operation_id for op in operations]},
            "check": {"type": "string", "enum": list(checks)},
        },
        "required": ["action", "check"],
        "additionalProperties": False,
    },
)
```

`selector="action"` selects an operation using the required `action` field. Its values come from `operations`. The `check` field identifies which CI check to inspect.

### 2. Give this job read-only access

`review.for_operations("read_check")` shows the model only the read operation. If the model asks to post a summary, the engine rejects the request before calling the handler. The handler just reads the local check results.

```python
class ReviewTools(LocalTools):
    def definitions(self, job):
        return (review.for_operations("read_check"),)

    async def execute(self, job, call):
        name = json.loads(call.arguments_json)["check"]
        return ToolResult(f"{name}: {checks[name]}")
```

### 3. Let the model read the test result

The model requests the test result. Dawnray validates the arguments and calls the tool. On the second turn, the model answers with the result.

Give each job its own ID, here `review-42`. Each new tool call also gets an ID such as `read-tests` that is unique across all turns of that job.

```python
def plan(request):
    last = request.messages[-1]
    if last.role is MessageRole.TOOL:
        message = ModelMessage(role=MessageRole.ASSISTANT, content_text=last.content_text)
    else:
        call = ToolCall(
            call_ref="read-tests", tool_ref="pull_request",
            arguments_json='{"action":"read_check","check":"tests"}',
        )
        message = ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))
    return ModelTurn(message=message)


engine = RuntimeEngine(
    RuntimeConfiguration().start("review-42", "How many tests passed on this pull request?"),
    model=ScriptedModel(plan),
    tools=ReviewTools(review),
    journal=MemoryJournal(),
    authorization=AllowAllAccess(),
)
state = asyncio.run(engine.run())
print(json.loads(state.job(state.root_ref).outcome_json)["answer"])
```

The program prints `tests: 128 passed`, the test result in the local data. `AllowAllAccess` approves the job's authorization requests. `definitions(job)` limits the operations available to this job.

## Resuming after a restart

### Save progress

[MemoryJournal](../src/dawnray_runtime/local.py) stores progress in memory. Its contents disappear when the process exits. For another worker to pick up the task, connect the journal to persistent storage.

A snapshot captures the current state of a task, including messages, tool calls and usage counters. Save the initial snapshot when the application accepts a job. The engine then calls `journal.save(snapshot, event, expected=previous)` as the job progresses.

Reject a stale `expected` snapshot, including reuse of one journal after a later attempt. Expired jobs cannot be reopened by reconciliation. Inside `save`, encode the snapshot as JSON with `dumps_snapshot(snapshot)`. Commit it with the event in one transaction and return when the commit succeeds. If several workers share the journal, check writer ownership and snapshot version in that same transaction.

### Load progress

Once the new worker owns the job, read the latest committed snapshot from the trusted journal. Use the same version of Dawnray that wrote it. Pass the snapshot text to `resume` below. The new engine keeps the original deadline and remaining call limits.

```python
from dawnray_runtime import RuntimeEngine, loads_snapshot


async def resume(saved_json, *, model, tools, journal, authorization):
    engine = RuntimeEngine(
        loads_snapshot(saved_json),
        model=model,
        tools=tools,
        journal=journal,
        authorization=authorization,
    )
    return await engine.run()
```

### What happens next

If the journal already contains `tests: 128 passed`, the new worker reuses that result. If the journal only shows that `read_check` started, Dawnray decides whether it can read the check again.

It checks whether the operation allowed retries when the model requested it and whether the tool still allows them now. If both checks pass and the job still has permission, time and calls left, Dawnray can make another attempt. Each retry counts toward the call limit.

| Situation                                             | Recovery behavior                                                                                                                                                              |
|-------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| A call started but the result is unknown              | By default, Dawnray marks the job `blocked` with reason `tool_result_unknown`. Later calls in the same turn stay pending.                                                      |
| The service accepted a request but the reply was lost | A tool can send `job.record_for(call).reference` to the service for lookup or deduplication. This ID stays the same across retries. Each attempt has a distinct `attempt_ref`. |
| A child job encounters a connection error             | If the outcome is unknown, `run()` passes the error to the caller. The parent can wait with `agent.wait` or check progress with `agent.read`.                                  |
| The journal saved a `blocked` state                   | Reloading returns that state. If a parent finishes first, children with unresolved calls retain the reason they stopped.                                                       |
| A save is unconfirmed or a worker loses ownership     | `RuntimeExecutionInterrupted` stops the run. The reason for an unconfirmed save is `journal_commit_unknown`.                                                                   |

If a child is independently cancelled before it starts or while it runs, `run()` raises `asyncio.CancelledError`. This applies whether the parent waits for a result or checks progress. Read the latest committed snapshot before deciding how to resume. When the parent finishes normally, the engine closes its remaining children as part of that transition.

Cancellation during a save also raises `asyncio.CancelledError`. Requests already sent to external services can still take effect.

### Reconcile an unconfirmed write

Verification and the wait for the journal commit share the original deadline. If that wait times out, let the writer finish and reload the latest snapshot. A receipt may already be saved.

For [SQLite](sqlite.md), load the latest state with a fresh journal after the previous worker stops. If a job is blocked with `tool_result_unknown`, bind the decision to its exact `attempt_ref`. Use the trusted service to check `record.reference`. Return the original `ToolResult` for a confirmed effect, `None` for uncertainty or `NotApplied()` **only** when the service guarantees that no outstanding attempt can take effect. A missing search result alone is insufficient. The application checks authority before and after verification.

```python
from dawnray_runtime.reconciliation import NotApplied, reconcile_call


async def settle(state, job_ref, attempt_ref, verify, journal, authorization):
    return await reconcile_call(
        state, job_ref=job_ref, attempt_ref=attempt_ref,
        verify=verify, journal=journal, authorization=authorization,
    )
```

The trusted application matches the service record to the execution reference, then reconstructs the full `ToolResult` using the original tool's rules. Preserve the outcome, result, blocking reason or response context. Use provider data as evidence and keep control of task state in the application. A terminal receipt stops the batch at the same point as in the original run. A rejection cannot confirm a write.

Pass the returned snapshot and the same journal to a new engine. Model-driven tasks still require their model after tool receipts have been saved. Confirmed absence allows one attempt under the existing permissions and limits. A new interruption needs fresh evidence. A closed parent cannot restart a child.

## Adapter interfaces

| Interface                                                             | Adapter behavior                                                                                 |
|-----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
| [ModelPort](../src/dawnray_runtime/ports.py)                          | Check provider limits and return a complete assistant turn. The engine dispatches tools.         |
| [RuntimeToolsPort](../src/dawnray_runtime/execution_ports.py)         | Supply the catalog, handlers, request context and final answer validation.                       |
| [RuntimeJournalPort](../src/dawnray_runtime/execution_ports.py)       | Commit each snapshot and event atomically and reject stale writers.                              |
| [RuntimeAuthorizationPort](../src/dawnray_runtime/execution_ports.py) | Recheck access on recovery and before model and tool calls. Interrupt the run on loss of access. |

### Control access to tools

- Single-operation tools can omit `selector`, `owner` and `category`. The built-in `FlatToolCatalog` supports flat objects with string, integer, number and boolean fields. It checks required and extra fields, enums, numeric ranges and string lengths.
- For nested arguments, implement [ToolCatalogPort](../src/dawnray_runtime/tool_catalog.py). Register [AGENT_TOOL_SPECS](../src/dawnray_runtime/tool_specs.py) alongside your tools. The engine supplies the built-in handlers, so you only bind your own.
- Return permitted operations in a consistent order from `definitions(job)`. You can select a subset of registered operations. The engine excludes a tool if you change its argument constraints or operation policies under the same name. Only the root job can use operations marked `delegatable=False`.
- `ModelRequestContext.deferred_tools` hides a definition for one turn. To revoke access, remove the operation from `definitions(job)` and check permissions at the resource. The fields `required_scopes`, `resources`, `effect` and `risk` describe the operation.

### Long messages and structured answers

Dawnray can fold long messages. The model can use `agent.read_context` to read the original text one page at a time.

Before sending a request, Dawnray measures its size as compact UTF-8 JSON, including messages, observations, tool definitions and any response schema. The same `RuntimeLimits.input_bytes` limit applies to ordinary and structured requests. An oversized request raises `ModelInputTooLarge` before the engine charges an attempt. The model adapter checks provider token limits separately. If the engine can compress more history, it repeats the check after compression.

Set `ModelRequestContext.response_schema_json` once the model has retrieved the material it needs. A `StructuredModelRequest` keeps references to previously folded messages. The engine leaves new material intact and offers no tools. The answer is a JSON object with unique keys and finite numbers. The adapter validates fields against the schema and raises `ModelResponseInvalid` on a mismatch. Buffered content can be sent after validation and authorization.

### Concurrency and completion

- Each engine runs one `run()` at a time. Parent and child jobs share the deadline and call limits. Use `delegation_depth` for maximum depth and `active_children` for concurrent children across the tree. Cap external timeouts with [remaining_execution_seconds](../src/dawnray_runtime/execution_budget.py).
- A model attempt counts at `model_started`. If the available tools change during that save, the engine rebuilds the request. The attempt still counts. Content and observation callbacks inherited by background tasks expire at the end of the model turn.
- The engine checks the planned operation and arguments before `tool_started`. For an unavailable tool, invalid arguments or a catalog error, return a `ToolResult` with `rejected=True`. The engine saves `tool_rejected` and charges one unit without creating an execution ID. A rejected retry leaves any earlier uncertain result open for verification.
- At `tool_started` the engine records an attempt and charges one unit. It then rechecks access and the tool binding before entering the handler. A change during that save can prevent dispatch. The attempt still counts once.
- A tool can return `completed`, `waiting_input` or `blocked`. The engine saves the status and result together at `tool_completed`. Later calls in the same turn stay pending. A blocked result can have empty text.
- To request a revision, `finalize` returns nonempty feedback without an outcome. A terminal outcome produces `job_finished`. If the journal saved only the answer, the engine may validate that answer again during recovery. When the journal has a terminal state, the engine returns it directly.

## Code review examples

These examples run offline. The comment service is simulated. Compare service-side deduplication with a read-only lookup after a worker exits.

| Topic                 | Source                                                                                                                                         |
|-----------------------|------------------------------------------------------------------------------------------------------------------------------------------------|
| Models and tools      | [Extract the PR title](../examples/01_basic_agent.py) · [Read the test result](../examples/02_tool_calling.py)                                 |
| Recovery              | [Resume interrupted CI reads](../examples/03_crash_recovery.py) · [Check for a comment after a lost reply](../examples/06_idempotent_retry.py) |
| Job trees and context | [Combine test shards](../examples/04_multi_agent.py) · [Retrieve the end of a lint log](../examples/05_context_management.py)                  |
| External writes       | [Compare three recovery strategies](experiment.md) · [Run the experiment](../examples/07_lost_reply.py)                                        |

[Shared CI data and tool definitions](../examples/_review.py) · [Script helpers](../examples/_support.py)

[Engine](../src/dawnray_runtime/engine.py) · [Tool dispatch](../src/dawnray_runtime/tool_dispatcher.py) · [State transitions](../src/dawnray_runtime/transitions.py) · [Contributing](../CONTRIBUTING.md)
