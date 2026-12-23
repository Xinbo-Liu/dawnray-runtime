# Integrating Dawnray

[Overview](../README.md) · [简体中文](integration.zh-CN.md)

How many tests passed on this pull request (PR)? Give an agent read-only access to the CI checks so it can answer that question. Then see how to resume the task after a restart.

## Installation

Use a fresh Python 3.12+ environment. The examples in this guide need only the core package, imported as `dawnray_runtime`. Run the commands from the source root containing `pyproject.toml`.

```sh
python -m pip install .
```

For LangChain or LangGraph, install both packages in one step instead. Import the [node](../integrations/langchain/README.md) from `langchain_dawnray` and the [middleware](../integrations/langchain/middleware.md) from `langchain_dawnray.middleware`.

```sh
python -m pip install . ./integrations/langchain
```

Pip may download build tools and framework dependencies. A checkout of `main` may include changes that have yet to reach PyPI. For a published version, use the guide and examples from the matching [source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases). Replace `VERSION` below with the published package version, without the `v` prefix.

### Published packages

Choose `python -m pip install "dawnray-runtime==VERSION"` for the [core](https://pypi.org/project/dawnray-runtime/) or `python -m pip install "langchain-dawnray==VERSION"` for the [adapter](https://pypi.org/project/langchain-dawnray/). For the adapter, choose a version available on both package pages. Pip installs the matching runtime and framework dependencies automatically.

### Offline installation

For the core, download the wheel and `SHA256SUMS.txt` from the same release. Verify the wheel's SHA-256 digest against the manifest, then run this command in the download directory.

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-VERSION-py3-none-any.whl
```

For the adapter, use a connected machine with the same operating system, architecture and Python version as the target. Start with an empty `wheelhouse`. The download includes the runtime and framework dependencies.

```sh
python -m pip download --only-binary=:all: --dest ./wheelhouse "langchain-dawnray==VERSION"
```

Check the runtime and adapter wheels against `SHA256SUMS.txt` and `LANGCHAIN-SHA256SUMS.txt` respectively. Copy the entire directory to the target and run the install command from its parent.

```sh
python -m pip install --no-index --find-links ./wheelhouse "langchain-dawnray==VERSION"
```

### Snapshot format and upgrades

Snapshot v1 contains exactly two fields. `format_version` is the integer `1` and `snapshot` holds the complete state. The package version and SQLite commit number are independent of the format version.

`dumps_snapshot` encodes data classes one level at a time. Each commit stores the full v1 state. Folding shortens the model input while preserving the original messages in the snapshot for authorized reads.

- **Check the record.** `loads_snapshot` raises `UnsupportedSnapshotVersion` (a `ValueError` from `dawnray_runtime.snapshot`) for a missing or unsupported version. Malformed data raises `ValueError`. In both cases preserve the record and stop recovery. Only an absent record can start a new operation.
- **Check the history.** Text must be encodable as UTF-8. Every job, including a finished child, must pair each reply with a unique call ID and matching tool name. Only pending calls in the final batch may lack replies.
- **Recover from SQLite.** Use [`SQLiteJournal.load`](sqlite.md#read-and-write-conflicts) to verify the snapshot against its committed event. Decoding JSON alone cannot establish that they belong together. Keep journals without commit digests with their original build.
- **Switch versions between operations.** Pause submissions and finish or reconcile pending work using its original packages, journal, graph checkpoints and identity settings. Include receipts the graph may still read. Keep unresolved writes on hold. Changing the journal, key or identity mode can repeat a write. Use the new version for new operations. On rollback, retain the matching packages to finish v1 tasks.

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
answer = json.loads(state.job(state.root_ref).outcome_json)["answer"]
assert answer == f"tests: {checks['tests']}"
assert state.model_calls == 2 and state.tool_calls == 1
print(answer)
```

The program prints `tests: 128 passed`, the test result in the local data. `AllowAllAccess` approves the job's authorization requests. `definitions(job)` limits the operations available to this job.

## Resuming after a restart

### Save progress

[MemoryJournal](../src/dawnray_runtime/local.py) stores progress in memory. Its contents disappear when the process exits. For another worker to pick up the task, connect the journal to persistent storage.

A snapshot contains the messages, tool calls and usage counters. Save it when accepting a job if you need a durable record before execution begins. The engine calls `journal.save(snapshot, event, expected=previous)` as the job progresses.

Inside `save`, encode the snapshot with `dumps_snapshot`. In a single transaction, check writer ownership and the expected prior state, then commit the snapshot and event together. Reject a stale predecessor even when the caller reuses the same journal instance. The engine treats a normal return from `save` as confirmation, even if the journal handled an error in another request. Return only after the commit succeeds. Propagate any error that leaves the commit in doubt.

If a custom `save` receives `asyncio.CancelledError`, keep cleanup bounded and re-raise the original exception, even if the transaction has committed. `reconcile_call` awaits the save task directly. If the driver catches cancellation and returns normally, the application may receive an updated snapshot and continue after a stop request. Wait for pending writes to finish and reload the journal to confirm the outcome.

### Load progress

Once the new worker owns the job, read the latest committed snapshot from the trusted journal. Use the same version of Dawnray that wrote it. Pass the snapshot text to `resume` below. The new engine keeps the original deadline and remaining call limits.

```python
from dawnray_runtime import RuntimeEngine, dumps_snapshot, loads_snapshot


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

Try the completed job from the example above. Reloading it preserves the answer and spends no additional calls.

```python
restored = asyncio.run(resume(
    dumps_snapshot(state), model=engine.model, tools=engine.tools,
    journal=engine.journal, authorization=engine.authorization,
))
assert restored == state
```

### What happens next

If the journal already contains `tests: 128 passed`, the new worker reuses that result. If the journal only shows that `read_check` started, Dawnray decides whether it can read the check again.

If you reopen an expired operation with a registered attempt but no receipt, use [read-only inspection](#inspect-an-expired-tool-call). A job may still show `running` if the last save was interrupted. Reopening it does not add a `job_blocked` event.

While time remains, a call whose original plan forbids retries blocks without a live tool lookup. A retry requires permission from both the original and current policies, current access and enough time and attempts.

| Situation                                             | Recovery behavior                                                                                                                                                              |
|-------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| A call started but the result is unknown              | By default, Dawnray marks the job `blocked` with reason `tool_result_unknown`. Later calls in the same turn stay pending.                                                      |
| The service accepted a request but the reply was lost | A tool can send `job.record_for(call).reference` to the service for lookup or deduplication. This ID stays the same across retries. Each attempt has a distinct `attempt_ref`. |
| A child job encounters a connection error             | If the outcome is unknown and time remains, `run()` propagates the error. The parent can wait with `agent.wait` or check progress with `agent.read`.                           |
| The journal saved a `blocked` state                   | Reloading returns that state. If a parent finishes first, children with unresolved calls retain the reason they stopped.                                                       |
| A save is unconfirmed or a worker loses ownership     | `RuntimeExecutionInterrupted` stops the run. The reason for an unconfirmed save is `journal_commit_unknown`.                                                                   |

### Cancellation and nested calls

To stop the whole run, cancel the task awaiting `run()`. A deadline or loss of write access also stops dispatch across the tree. Even if authorization has just succeeded, a nested call must still belong to an active run and an open branch. An independent task cannot dispatch after its originating run exits, even if the same engine starts another run.

An active child can stop dispatch across the tree even if the parent never calls `agent.wait`. This happens when the child propagates `RuntimeExecutionInterrupted` (even when grouped with a cancellation), a runtime timeout or a group containing only runtime timeouts. Unless other interruptions need to be combined, `run()` propagates the original exception or group. An ordinary child error ends only that branch if it has no call awaiting verification. If the callback handles the error and returns on time, other branches can continue.

For example, an approval lookup may time out after the engine registers a model request or a tool call. If the timeout must leave the worker, the engine stops dispatch before using the remaining time to record that the request was never sent. Even a branch that just passed its access check cannot send a request during that save. Reload the journal. If no write needs verification and time and attempts remain, the application can resume. Other branches may have recorded only the start of an attempt. Check their outcomes individually.

Once the journal confirms that a branch has closed, that branch and its descendants stop. Other branches can continue immediately. If a nested call was waiting for a separate journal to confirm a tool receipt or the result of `reconcile_call`, check that journal separately. A late confirmation failure does not change the error that the root job reports for a later, independent failure.

**If the application cancels `run()`, it receives only the first `asyncio.CancelledError` delivered to the entry point.** A later storage error neither replaces the cancellation nor appears in its notes. The engine decides whether to finalize expired work before it tells the workers to stop.

- **Cancellation comes first.** The engine skips deadline finalization even if the deadline passes during cleanup. The last event may be `tool_started`. If the engine first observes both signals together, cancellation takes precedence unless the run or its caller has already confirmed expiry.
- **The run or its caller has already confirmed expiry.** The engine continues to [check and record unresolved calls](#when-the-run-reaches-its-deadline). Cancellation during worker cleanup, lock acquisition or commit confirmation leaves that decision and the original time limit in place. It cannot trigger another save of the same attempt. The caller may have to wait for finalization to finish.

Requests and transactions already in flight can still take effect. Before transferring write access, wait for the original worker to exit and for background writes to settle. Reload each journal separately. Resume with a new engine if a commit went unconfirmed or the original worker lost write access.

If you cancel an active child separately, `run()` stops dispatch and propagates cancellation once it observes it. Other jobs can still dispatch before then. When a task group forwards cancellation or several requests overlap, `asyncio` may omit the message. Record the reason when requesting cancellation if you need it. The message has no bearing on finalization.

If an authorization, tool or verification callback receives `asyncio.CancelledError`, keep cleanup bounded and re-raise the original exception. When a branch closes and the run then exits, the engine sends just one cancellation to each affected worker so it can release resources such as connections. Once the runtime forwards cancellation to an authorization or lookup callback, the callback's deadline cannot interrupt cleanup again. Join tasks you create before leaving the callback, including any you protect with `asyncio.shield`. Check the outcomes of tasks you cancel yourself or leave running in the background.

Cancelling the task awaiting `read_tool_history`, `inspect_expired` or `reconcile_call` prevents further reads, retries and service lookups, even if authorization just completed. A read already submitted to a worker thread can finish. The runtime discards late results. If the outer run stops during verification, the executor ignores late receipts and `NotApplied()`. If the operation still has time left and the reloaded journal lacks a receipt, verify it again under the same identity.

`ToolExecutor` checks access in separate tasks before reading the journal and before delivering a result. The read-only APIs and `reconcile_call` also run authorization and lookup in a separate task. When evidence needs saving, `reconcile_call` checks the original deadline and directly awaits the save task. This keeps task group errors handled by a callback or driver from altering the caller's cancellation state. Scheduling time counts toward the deadline. Tasks inherit the context at creation. Assigning a new value to a `ContextVar` changes its binding only in the current context.

The engine combines only interruptions that affect recovery from the same shutdown. Once a callback handles a local error and returns within its deadline, that error has no effect on later calls. An unconfirmed commit takes precedence over a write conflict, followed by a finalization timeout and then an unknown tool outcome.

For example, an outer worker may lose write access while an inner operation saves a tool receipt or verification result. If the wait for confirmation is cancelled and the cancellation escapes the callback, `run()` reports `journal_commit_unknown` with `journal_stale_writer` in an exception note. This applies when awaiting directly, using a task group or re-raising a cancellation returned by `gather`. Stop writing to the contested journal. Once the writers have stopped and pending transactions have settled, transfer ownership and reload both journals.

### When the run reaches its deadline

The snapshot stores the operation deadline. Each run converts the time left into a monotonic time limit and uses the earlier of that limit and the caller's deadline. The run stops when its time runs out even if the system clock lags. While time remains, the root job propagates ordinary tool errors such as a service `TimeoutError`.

Nested calls that inherit the same deadline share a timer. **When a callback misses its deadline, the earliest runtime timeout in that callback determines the timeout reason.** For example, an access check awaits a history query in another task. The query times out first, then the access check expires while that task releases its connection. The caller still receives `inspection_timeout`. If the callback handles the timeout and returns on time, later calls are unaffected. A service's own `TimeoutError` and exhausted quotas follow separate rules.

If an inner save fails or the wait for confirmation is interrupted, the callback can still handle the interruption within its deadline. Once that callback expires, each active run on the call path stops dispatch. Other branches cannot send new requests while cleanup is in progress. A branch that has already closed remains responsible for checking its own commits. If only the wait in `reconcile_call` expires, the caller still receives the original timeout. Reload the journal to find out whether the transaction committed.

The run deadline includes the final commit. If the journal confirms a tool receipt or final answer after the deadline, `run()` reports a timeout and keeps the confirmed result. Reload the completed snapshot to use that result without sending another request.

The run deadline still applies while a tool cleans up after its own timeout. Whichever job notices expiry first, `run()` signals the other workers to stop and waits for them to exit before checking the last commit.

If the application has not cancelled `run()`, the engine reports `journal_commit_unknown` when the journal cancels its own wait before confirming a blocked state or groups a storage error with the cancellation of another wait. The transaction may still commit. Wait for pending writes to finish, reload the journal and resume with a new engine. Once `save` returns normally, cancelling the save task alone cannot revoke the confirmation or change why the run stopped.

If the outer deadline arrives while the inner engine cannot confirm a commit of execution progress or a blocked state, the caller also receives `journal_commit_unknown`. The outer engine can still record unresolved calls if it retains ownership of its journal and its last commit was confirmed. If that save times out, the exception carries `deadline_finalization_timeout` in a note.

Within a single job tree, once the commit outcome is known, the engine applies these rules.

- **Only the enclosing limit expired.** A write that cannot be retried safely blocks its job. A retryable call keeps its original registration and its job stays `running` only if all ancestors can continue. The next run checks the current retry policy, access and remaining attempts.
- **The operation reached its own limit.** If the snapshot has expired or the run has used up the time calculated from it, the engine records all outstanding attempts as blocked, including calls originally marked safe to retry.

A parent waiting in `agent.wait` can remain open while the application verifies the child's write. After the wait, the engine checks that the parent can still run before requesting access to the child's result. An expired parent sends no further authorization request, even if the child has just finished.

If the parent's own write needs verification, its children must stop too. The engine records a separate blocking event for each unresolved call, starting with the deepest children. Once reconciliation returns the parent to `running`, reconcile each blocked child separately to resume that branch.

Each save records the `blocked` status, the `tool_result_unknown` reason and a `job_blocked` event identifying the original attempt. **The tree's one-second finalization budget starts when the last worker exits.** Scheduling, lock acquisition and confirmation of all blocking events share that second. No new save starts once time runs out. Under the lock, the engine skips attempts that already have a receipt or have been superseded. A background transaction can still complete. Custom journals can call `remaining_execution_seconds(transport_timeout)` to bound their own waits. Model calls, tool execution, lookups and retries keep their original deadline.

- `RuntimeBudgetExhausted("deadline_exhausted")` ends the run even if all required saves succeeded. Check the snapshot deadline before resuming.
- `RuntimeExecutionInterrupted("deadline_finalization_timeout")` means the time for saving blocked states ran out. A synchronous write can block the event loop until it returns. Even if the last write has committed, the engine reports the timeout and keeps the confirmed snapshot.
- `RuntimeExecutionInterrupted("journal_commit_unknown")` means the outcome of a commit is uncertain. After either a save timeout or an unconfirmed commit, wait for the writer to finish and reload with a new journal.
- After the operation expires, use [read-only inspection](#inspect-an-expired-tool-call). An interrupted write can leave an unresolved attempt in a running job.

### Reconcile an unconfirmed write

If a worker stopped after `tool_started`, first find out what happened to that attempt. The event records the intent to call the tool. The service may already have applied the write, even if no reply reached the worker.

1. **Find the attempt.** Wait for the previous worker and any pending save to finish. With [SQLite](sqlite.md), open a new journal and load the latest snapshot. Reuse a confirmed receipt. For a blocked write, read `record = state.job(job_ref).blocked_call`. If it is `None`, this job has no blocked attempt to reconcile. Check the job state and deadline before resuming.
2. **Check the service.** While time remains, pass `record.attempt_ref` to `reconcile_call`. In `verify(record)`, use the stable `record.reference` to look up the write. The runtime checks access before and after lookup. An empty search can still mean a delayed write.
3. **Supply evidence.** `reconcile_call` uses the original deadline for lookup and saving evidence. If only the deadline interrupts the wait for confirmation, the caller receives `deadline_exhausted`. A storage error that leaves the commit unconfirmed or an outer write conflict that cancels the wait results in `journal_commit_unknown`. Wait for the writer and reload the journal. Once the operation expires, use [read-only inspection](#inspect-an-expired-tool-call).

| Evidence returned by `verify`            | What the runtime commits                                                                     |
|------------------------------------------|----------------------------------------------------------------------------------------------|
| `None`, including an inconclusive search | Nothing. Keep the attempt blocked.                                                           |
| `NotApplied()`                           | Resume only if the service guarantees no previous attempt took effect or can complete later. |
| Original `ToolResult` with an outcome    | Commit the outcome directly. A child needs no free execution slot.                           |
| Original `ToolResult` without an outcome | Save the receipt and resume the job. The confirmed call is skipped.                          |

If resuming a child would exceed `active_children`, the runtime reports `runtime_active_children_exceeded` and leaves the journal unchanged. Reload and verify the same attempt when a slot is free.

```python
from dawnray_runtime.reconciliation import NotApplied, reconcile_call


async def settle(state, job_ref, attempt_ref, verify, journal, authorization):
    return await reconcile_call(
        state, job_ref=job_ref, attempt_ref=attempt_ref,
        verify=verify, journal=journal, authorization=authorization,
    )
```

The trusted application matches the service record to the execution reference, then reconstructs the full `ToolResult` using the original tool's rules. Preserve the outcome, result, blocking reason or response context. Use provider data as evidence and keep control of task state in the application. A terminal receipt stops the batch at the same point as in the original run. A rejection cannot confirm a write.

Pass the returned snapshot and the same journal to a new engine. Model-driven tasks still require their model after tool receipts have been saved. Confirmed absence allows one attempt under the existing permissions and limits. A new interruption needs fresh evidence. A child marked `cancelled` cannot restart. A child blocked on an unknown outcome can be reconciled separately once its parent is `running`.

### Inspect an expired tool call

Wait for the worker to stop and pending writes to finish. Once the system clock reaches the snapshot's `deadline_unix`, use [read-only inspection](execution.md#inspect-an-expired-write) even if the job still appears to be running. A crash can prevent the worker from recording the blocked state.

For a native job, pass the original `ToolCall` and its operation ID in `NativeTarget(root_ref=..., job_ref=..., call=..., operation_id=...)` from `dawnray_runtime.inspection`. Verify the resource and current read permission outside the model. The built-in agent tools are excluded.

A pending child call can be checked after its parent closes. Neither job restarts. To read the [history](sqlite.md#tool-events) of one authorized job, supply only the root and job references. A confirmed delivery, registration and provider lookup have different meanings. An event by itself cannot prove that a provider applied a write.

## Adapter interfaces

| Interface                                                             | Adapter behavior                                                                                 |
|-----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
| [ModelPort](../src/dawnray_runtime/ports.py)                          | Check provider limits and return a complete assistant turn. The engine dispatches tools.         |
| [RuntimeToolsPort](../src/dawnray_runtime/execution_ports.py)         | Supply the catalog, handlers, request context and final answer validation.                       |
| [RuntimeJournalPort](../src/dawnray_runtime/execution_ports.py)       | Commit each snapshot and event atomically and reject stale writers.                              |
| [RuntimeAuthorizationPort](../src/dawnray_runtime/execution_ports.py) | Recheck access on recovery and before model and tool calls. Interrupt the run on loss of access. |

### Control access to tools

An authorization callback returns `None` on success and raises on denial. Any other return value, including a boolean, raises `PermissionError`. Raise `RuntimeExecutionInterrupted` to stop the entire task tree. When `run()` finds a root that has already stopped, it returns the snapshot directly. The application must authorize access to stored results.

- Single-operation tools can omit `selector`, `owner` and `category`. The built-in `FlatToolCatalog` supports flat objects with string, integer, number and boolean fields. It checks required and extra fields, enums, numeric ranges and string lengths.
- For nested arguments, implement [ToolCatalogPort](../src/dawnray_runtime/tool_catalog.py). Register [AGENT_TOOL_SPECS](../src/dawnray_runtime/tool_specs.py) alongside your tools. The engine supplies the built-in handlers, so you only bind your own.
- Return permitted operations in a consistent order from `definitions(job)`. You can select a subset of registered operations. The engine excludes a tool if you change its argument constraints or operation policies under the same name. Only the root job can use operations marked `delegatable=False`.
- `ModelRequestContext.deferred_tools` hides a definition for one turn. To revoke access, remove the operation from `definitions(job)` and check permissions at the resource. The fields `required_scopes`, `resources`, `effect` and `risk` describe the operation.

### Long messages and structured answers

Dawnray can fold long messages. The model can use `agent.read_context` to read the original text one page at a time.

Before sending a request, Dawnray measures its size as compact UTF-8 JSON, including messages, observations, tool definitions and any response schema. The same `RuntimeLimits.input_bytes` limit applies to ordinary and structured requests. An oversized request raises `ModelInputTooLarge` before the engine charges an attempt. The model adapter checks provider token limits separately. If the engine can compress more history, it repeats the check after compression.

Set `ModelRequestContext.response_schema_json` once the model has retrieved the material it needs. A `StructuredModelRequest` keeps references to previously folded messages. The engine leaves new material intact and offers no tools. The answer is a JSON object with unique keys and finite numbers. The adapter validates fields against the schema and raises `ModelResponseInvalid` on a mismatch. Buffered content can be sent after validation and authorization.

### Model request logs

By default, `model_started` carries the full request that passed preflight, including the visible messages, tool definitions, host observation and any output constraints for that turn. Registration alone does not prove dispatch.

`SQLiteJournal` stores the event with its private payload. The `MemoryJournal` in the example keeps only the latest snapshot. `read_tool_history` returns tool events only. Protect stored requests with the same access controls as the original input, including private continuation data.

Long tasks can log the same history many times. Use `log_first_n_model_requests` when constructing `RuntimeEngine` to control how many requests to keep.

- Omit the argument or pass `None` to keep every request.
- Pass a positive integer such as `log_first_n_model_requests=10` to keep the first 10 requests. Later attempts still emit `model_started` with `{}` as the payload.
- Pass `0` to use `{}` from the first attempt. Negative numbers, booleans and other non-integers raise `ValueError`.

The root and all its children share the snapshot's `model_calls` counter in commit order. Each registered retry or correction counts. Pass the same setting again on restart to keep the limit. Changing it affects only future registrations and leaves the counter and prior events intact.

The setting affects only the request payload in `model_started`. Even at `0`, snapshots, responses and tool events can contain private data. The snapshot may lack turn-specific observations needed to reconstruct an omitted request. Model inputs and recovery rules are unchanged.

### Model attempts and recovery

The engine checks the live catalog and handler bindings when building a request. Preflight failures consume no attempts. At `model_started` the attempt counts toward the limit. The engine then authorizes the saved job and rechecks its tools.

- **Selection changed.** The engine records the unsent attempt and rebuilds the request within the remaining budget.
- **Authorization or catalog lookup raised before generation.** If the job is still active and the write can commit, `model_failed` records `dispatched=false` and `reason=model_not_dispatched`. The root caller receives the error. Restore access and reload the journal. The original deadline and spent attempt still apply.
- **Delivery is uncertain.** A cancelled or unconfirmed commit requires a fresh read. Losing access after generation does not prove the request was unsent. If `model_inflight` remains set, recovery normally blocks the job with `model_result_unknown`. A job generating a final answer with `response_context_json` set and `correcting_response` false can regenerate it within the original limits. That phase offers no tools.

Content and observation callbacks inherited by background tasks expire at the end of the turn.

### Tool dispatch and completion

- Before `tool_started`, the engine checks the operation and arguments. For an unavailable tool, invalid arguments or a catalog error, the host returns a `ToolResult` with `rejected=True`. A first rejection records `tool_rejected` and consumes one unit without creating an execution ID. A rejected retry leaves any earlier uncertain result open for verification.
- `tool_started` records an attempt and consumes one unit. Before dispatch the engine checks access, tool identity, lifecycle, parameter constraints, operation policy and the registered handler with its optional validator. A withdrawn, replaced or duplicate binding prevents dispatch. The attempt still counts only once.
- A tool may end the job with `completed`, `waiting_input` or `blocked`. The engine saves the status and result together at `tool_completed`. Later calls stay pending. A blocked result can have empty text.
- `finalize` can request a revision by returning nonempty feedback without an outcome. A terminal outcome produces `job_finished`. If only the answer was saved, recovery may validate it again.

Each engine runs one `run()` at a time. Parent and child jobs share the deadline and call limits. Use `delegation_depth` for maximum depth and `active_children` for concurrent children across the tree. Cap external timeouts with [remaining_execution_seconds](../src/dawnray_runtime/execution_budget.py).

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
