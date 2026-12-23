# Changelog

## 1.0.0 · Stable

Dawnray 1.0 pairs the standard-library runtime with an optional LangChain and LangGraph adapter. Both require Python 3.12 or later. Installing `langchain-dawnray` selects the same version of `dawnray-runtime`.

### Recovery after a timeout or cancellation

- When an operation expires during execution, the engine stops dispatching work. After the last worker exits, the task tree shares one second to record unresolved calls as blocked. The resulting `job_blocked` events identify the original attempts. This interval allows no further tool calls or retries.
- A confirmed receipt remains available even if the caller received a timeout. If saving blocked states times out (`deadline_finalization_timeout`) or a commit is uncertain (`journal_commit_unknown`), wait for pending writes to finish and reload the journal. After expiry, use `inspect_expired` or the adapter's `inspect_expired_tool` to check an unresolved write without resuming the workflow.
- Cancelling the task awaiting `run()` propagates its first `CancelledError`. Cancellation alone does not start deadline cleanup. If the engine already detected expiry, cleanup continues without extending its budget. Requests already sent and transactions in progress can still take effect.
- If a callback misses its deadline, the earliest runtime timeout in that callback determines the timeout reason. A timeout handled within the callback's budget does not affect subsequent calls.

### Upgrading from Beta

The adapter now declares LangGraph 1.3.2 as its minimum, matching the requirement of LangChain 1.6.0. If you lock framework versions, resolve LangChain and LangGraph together.

Snapshot format v1 is unchanged. Finish or reconcile outstanding operations with the packages, journal, graph checkpoints and identity settings that recorded them. Keep dependent work on hold while a write remains uncertain. Start new operations with the new version. Changing keys or storage to bypass an unresolved call can repeat the write.

### 中文升级说明

适配器将 LangGraph 的最低版本调整为 1.3.2，与 LangChain 1.6.0 的要求一致。若项目锁定了框架版本，请同时检查两者的兼容性。

本版沿用 v1 快照格式。升级前，请用原版本、日志、图检查点和身份配置处理未完成的操作。若写入结果仍待核实，请暂停依赖该结果的步骤。更换业务键或日志可能导致重复写入。

操作到期后，引擎停止派发新请求。最后一个工作任务退出后，整棵任务树共用一秒记录待核实的调用。应用主动取消时，调用方收到原始取消异常。若引擎此前已确认到期，收尾会继续，但时限不变。

超时或取消后，已发出的请求仍可能生效。若保存阻塞状态超时（`deadline_finalization_timeout`）或提交结果不明（`journal_commit_unknown`），请等后台写入结束后重读日志，复用已确认的回执。对已过期且结果不明的写入，可用 `inspect_expired` 或适配器的 `inspect_expired_tool` 做只读核实。

### Contributors

Thanks to the Dawnray Runtime contributors for the recovery tests, integration examples and bilingual guides.

## 0.1.0b3 · Beta

### Recovery and upgrades

Snapshot format v1 requires an explicit version, UTF-8 text and a matching tool reply history for every job. A completed host operation requires a successful receipt. Unversioned, unsupported and inconsistent records stop recovery. Finish or reconcile existing operations with their original packages, journal, checkpoints and identity settings. Switching keys or storage can repeat a write.

SQLite binds each snapshot to its commit number and event with a SHA-256 digest. Recovery stops if the digest is missing or inconsistent. Finish pending operations with the build that wrote their journal. Subsequent writes also check the exact snapshot text and latest event. Reads wait for transient locks, including WAL recovery, within the lock timeout and execution budget.

`RuntimeEngine` keeps the full request in `model_started` by default. Set `log_first_n_model_requests` to keep request bodies only for the first N attempts across the task tree, or to `0` to omit them throughout. Snapshot encoding avoids an intermediate copy of the task tree and preserves the canonical v1 JSON.

### Tool history and inspection

- Tool events keep execution and attempt references across model turns. Read authorized history with `read_tool_history`. Earlier events may be archived or lack attempt metadata.
- Use `inspect_expired` for pending writes after the deadline. The graph adapter also supports `inspect_expired_tool` from the saved checkpoint. These reads never settle an attempt or resume a workflow.
- The first-run guide uses the local lost-reply experiment. Workflow tests cover interrupted ticket creation, notification and asynchronous delivery.

### Authorization and dispatch

- Authorization callbacks return `None` on success and raise on denial. With a callback configured, `ToolExecutor` checks access before journal lookup and again before delivery.
- Model requests and tool calls share live catalog and handler checks. If the tool selection changes during registration, the engine rebuilds the request within the remaining budget. If access or a catalog check fails before generation, a committed `model_failed` event records that the request was not sent. The attempt still counts.
- Uncertain writes that forbid retries wait for verification. A child can accept a terminal receipt even when other children occupy all execution slots.

### LangGraph and LangChain

The optional adapter requires the matching runtime. Both entry points isolate each call's plan and check that authorization and injection use the same state. Identity is thread-local by default. To hand off an operation after the original worker stops, use `identity_mode="business"` with a trusted scope, stable key and async authorization callback.

## 0.1.0b2 · Beta

Use `ToolExecutor` to protect an existing Python operation or `SQLiteJournal` to resume an agent on one machine. The optional `langchain-dawnray` package includes an async LangGraph node and LangChain middleware. The runtime source distribution includes offline fault experiments and examples for MCP, OpenAI Agents SDK, CrewAI and local Qwen inference.

The serial node checks the tool name and call ID before accepting a receipt. Both the node and middleware require a graph checkpointer. Each new attempt uses the tool's original Pydantic validators with the current injected arguments. Reading or verifying a saved result skips this input check.

The runtime checks each planned operation before recording an attempt. Unavailable tools and invalid arguments produce a rejection receipt in one commit. A rejected retry preserves the previous uncertain result. An enclosing execution budget now also bounds the wait to read the journal.

Model-driven tasks keep their execution mode across restarts. A recovered native tool result preserves its terminal state or response context. A failed authorization check before dispatch leaves earlier unresolved attempts intact. The original deadline covers verification and the wait for the journal commit. A saved receipt remains available for an authorized read after a timeout.

Beta 2 is the first release on PyPI for both [dawnray-runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) and [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/). Install the adapter to get the matching runtime automatically. The wheels and source distributions on PyPI match the [GitHub release](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2), which also provides a source ZIP, `SHA256SUMS.txt` and `LANGCHAIN-SHA256SUMS.txt`.

A trusted application can reconcile a blocked tool attempt with an external receipt or proof of non-execution. A negative confirmation permits one new attempt under the original limits. Finish open tasks with the build that saved them before upgrading. The new snapshot format records the origin of the execution plan. Custom journals must accept `save(snapshot, event, *, expected=None)` and reject a stale predecessor in the commit transaction.

## 0.1.0b1 · Beta

Dawnray's first public Beta lets Python agents resume a task after a restart, even when the model requested several tool calls in one turn.

### Recovery

- Dawnray saves the plan before the first call. After a restart, it reuses saved results and continues with the next unfinished call.
- If a call started but its result is unknown, the job stops for review by default. Set `safe_retry` on operations that can run again. Retries keep the execution ID so a service can recognize a repeated request.
- Child jobs share the parent's deadline and call limits. The engine rechecks access before resuming work.

### Installation

Use Python 3.12 or later. Download the wheel from the release assets and run the following command in the download directory.

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-0.1.0b1-py3-none-any.whl
```

Import the package as `dawnray_runtime`. The source archive includes integration guides in English and Simplified Chinese. Finish existing tasks with the version that saved their snapshots.

## 0.1.0a6 · Alpha

### Recovery

- When a retry is rejected before dispatch, the job retains the unconfirmed call, records `tool_result_unknown` and leaves later calls pending.
- If a child tool loses its reply, `run()` propagates the connection error. On recovery, the engine checks the original plan, current access and remaining budget before reusing the execution ID. Closing the parent leaves unresolved child calls blocked for reconciliation.
- If a child is cancelled independently, `run()` raises `asyncio.CancelledError` even when the parent only checks progress. Normal parent completion still closes its children.

### Model requests and packaging

- Ordinary and structured requests share a UTF-8 byte check before model dispatch. Model adapters check provider limits.
- Stream observers allow cancellation to reach the caller. Nested content receivers propagate the original error.
- Release verification compares the checkout, source ZIP, source distribution and wheel before installation. It checks both distributions against the committed package description, including when the version stays the same.
- The build checks the release stage in both READMEs, the package description, the development status classifier and this changelog. Public releases start with Beta. Publishing to PyPI requires a separate opt-in.

### Documentation

- The guides and six offline examples follow a pull request review, from reading CI checks to recovering a comment after a lost reply.

## 0.1.0a5 · Alpha

### Runtime

- A model turn's tool calls are saved as a batch before dispatch. Recovery reuses confirmed results and blocks on an unknown outcome by default.
- Structured requests retain their schema when history is folded. The engine rejects tool calls in structured answers and checks the request size before charging an attempt.
- Recovery can validate a saved answer again if its terminal state is pending. Regression coverage includes cancellation during a child save and loss of the final commit acknowledgment.

### Package

- The distribution is `dawnray-runtime` and the Python import is `dawnray_runtime`. Upgrading from earlier previews involves reinstalling the package in a clean environment and updating imports.
- The source distribution includes offline demonstrations of cross-process recovery and deduplication of repeated writes.

## Version compatibility

Dawnray supports Python 3.12 and later. Resume each task with the version that wrote its snapshot.
