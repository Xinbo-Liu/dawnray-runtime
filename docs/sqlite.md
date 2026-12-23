# SQLite journal

[Integration guide](integration.md) · [简体中文](#单机持久化)

Use one local database file for many jobs. Give each new job a unique root ID. On restart, open a fresh journal for the same ID and pass the recovered snapshot and that journal to the engine.

```python
from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import RuntimeEvent


async def run_review(database, root, *, model, tools, authorization):
    journal = SQLiteJournal(database)
    state = await journal.load(root)
    if state is None:
        state = RuntimeConfiguration().start(root, "Summarize the CI checks.")
        await journal.save(state, RuntimeEvent("accepted", root))
    return await RuntimeEngine(
        state, model=model, tools=tools, journal=journal, authorization=authorization,
    ).run()
```

Use a persistent file in an existing directory. A journal instance follows one root and its children. Call `load` once at startup, using the same file, root ID and Dawnray version on restart. A new root can also be saved directly. Each save updates the snapshot and appends one event in a single transaction. Each operation closes its connection.

Run these blocks together for an offline check. The second call opens a new journal and recovers the original answer. Only the first call reaches the local model. The temporary database lasts for this example only.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from dawnray_runtime.local import AllowAllAccess, LocalTools, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelMessage, ModelTurn

calls = []


def summarize(request):
    calls.append(request.trace_id)
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="Checks passed"))


with TemporaryDirectory() as folder:
    database = Path(folder) / "reviews.db"
    ports = dict(model=ScriptedModel(summarize), tools=LocalTools(), authorization=AllowAllAccess())
    first = asyncio.run(run_review(database, "review-42", **ports))
    restored = asyncio.run(run_review(database, first.root_ref, **ports))
    assert first == restored and calls == [first.root_ref]
    assert restored.job(first.root_ref).messages[-1].content_text == "Checks passed"
```

## Read and write conflicts

Each commit stores a SHA-256 digest in `dawnray_events.commit_digest`. It covers the commit number (`version`), the event fields and the canonical v1 snapshot, including its root ID. Keep the latest event with each snapshot. Earlier events may be archived.

`load` reads the snapshot and latest event in one transaction and checks their commit numbers and digest before returning the state. A change to an in-flight flag or attempt count can leave a valid v1 document but invalidate the commit. Whitespace and field order in the outer JSON do not change the decoded snapshot.

Only a root with neither a snapshot nor events returns `None`. A failed load raises `RuntimeExecutionInterrupted`. Preserve the record and stop recovery.

- `journal_snapshot_unsupported` means the format version is missing or unsupported. See [snapshot format and upgrades](integration.md#snapshot-format-and-upgrades).
- `journal_read_failed` covers malformed data, inconsistent records, a missing or mismatched digest and database read errors. A journal without commit digests stays with the build that wrote it. Never infer a missing digest from the current contents.

Each save checks the previous commit in the write transaction. A duplicate initial insert or existing events for a new root raise `RuntimeExecutionInterrupted` with `journal_stale_writer`. Subsequent saves require the last confirmed commit number, exact snapshot text, event and digest. Even a formatting change after a load causes the same conflict and rolls back the write.

**Run only one worker per root.** Version checks protect committed progress, but two workers could both send a request before either commits. Cancelling a save stops the wait. Its background transaction can still commit.

Before transferring ownership, confirm that the old worker has stopped and all pending writes have finished. A successful read or a fixed delay cannot establish this. If you cannot confirm completion in the same process, defer the handoff. Once you have write access, create a new `SQLiteJournal` and call `load` with the original root ID. For [a single operation](execution.md#recover-a-call), `ToolExecutor` reloads the journal when you reuse the original identity.

`load`, `read_tool_history` and `inspect_expired` retry busy reads, including temporary contention during WAL recovery. The earlier of the lock timeout and the execution deadline limits the wait. The journal checks before submitting each read to a thread, including retries. On timeout or cancellation, it stops retrying, waits for any submitted read to release its connection and discards late results. The inspection APIs open an existing database in read-only mode and never obtain a write position. For recovery, load a fresh journal instance to obtain the version needed for the next write.

### Tool events

To investigate a lost reply, follow one `execution_ref` across attempts. Each tool event and its snapshot share one commit.

1. **Registration.** Each `tool_started` consumes budget and assigns a new `attempt_ref`. A rejection before registration creates no new attempt. A registered request may never have reached the handler.
2. **Service outcome.** Look up the stable execution reference at the provider. A tool-related `job_blocked` records uncertainty. Only attempts through `absent_through` are confirmed to have had no effect. A later attempt still needs its own evidence.
3. **Receipt.** A handler result produces `tool_completed`. Check `rejected` for a business rejection. A receipt confirmed through lookup produces `tool_reconciled`. Use the latest snapshot for recovery and [read-only inspection](execution.md#inspect-an-expired-write) after expiry.

Custom journals must preserve the private `payload_json` array. It contains the tag `dawnray.tool.v1`, attempt metadata and the original JSON object. The third element holds the call at registration, the original domain receipt when one exists, or an empty object. Receipt fields cannot override the metadata. The public history projection omits both the payload and the host's business key.

Use `dawnray_runtime.inspection.read_tool_history` with an authorized `NativeTarget(root_ref=..., job_ref=...)` or an `OperationTarget` from `dawnray_runtime.identity`. Supply the file, `target`, async `authorize` and `timeout_seconds`. Access is checked before each read and again before delivery. If you cancel the query, it stops before the next read and discards any page that arrives late, even if the callback returns normally.

Each page scans up to `limit` root commits (1–1000, default 50) through the first page's upper version. Pass `next_cursor` as `cursor` until it is `None`, even for empty pages. A cursor outside the original target or version range raises `history_cursor_invalid`.

Only runtime tool events for the requested job appear in the result. Other jobs, application events and blocks unrelated to tools still count toward the page window. A missing root version sets `has_gap`. An older object payload yields `attempt=None`.

Each scanned row must belong to a job in the current snapshot. An invalid job ID, missing call ID, malformed payload, incomplete registration or inconsistent attempt raises `journal_read_failed`. For a single operation, the receipt event must match the saved identity, counts and rejection status. A rejection before dispatch cannot settle an earlier unresolved attempt.

Earlier snapshots are unavailable for verifying earlier digests. A page without a gap does not prove that every historical field is intact. Never use history as permission to retry.

Protect the file and its directory. The digest detects accidental corruption. Anyone with write access could replace both the record and its digest. Snapshots and events can include private messages, tool arguments and results. Plan retention for the event history.

## 单机持久化

把上面两段代码放进同一个文件即可离线验证。第二次调用重新打开同一个数据库，按原根任务标识找到上次的答案。两次调用合计只请求了一次模型。示例结束时会自动删除临时数据库，实际接入时请把文件放在能长期保留的本地目录中。

同一个数据库可以保存多个任务。每次运行都创建独立的 `SQLiteJournal` 实例。示例启动时先调用一次 `load`，只有任务不存在时才保存初始快照。若已确定是新任务，也可以直接调用 `save`。恢复旧任务时，请沿用原根任务标识、数据库文件和 Dawnray 版本。

每次保存时，日志把最新快照和一条事件写入同一个事务。这样，新进程既能读到当前进度，也能核实是哪一次操作推进了任务。操作结束后，日志会关闭连接。

### 读取失败和写入冲突

仅凭一份格式正确的快照，无法判断它是否对应最近一次提交。因此，每次提交都会把 SHA-256 摘要写入 `dawnray_events.commit_digest`。摘要覆盖提交序号（`version`）、事件各字段和按统一方式编码的 v1 快照，其中包括根任务标识。每个任务都要保留最新快照及其对应事件，更早的事件可以归档。

`load` 在同一事务中读取快照和最新事件，核对提交序号和摘要后才返回状态。即使快照仍符合 v1 格式，改动 `model_inflight`（表示模型请求尚无结果）或尝试次数也会导致校验失败。只调整外层 JSON 的排版或字段顺序，不会改变解码后的内容。

只有根任务既无快照也无事件时，`load` 才返回 `None`。若抛出 `RuntimeExecutionInterrupted`，请保留记录并停止恢复。若将读取失败当成记录不存在，可能会重复执行原任务。

- `journal_snapshot_unsupported` 表示缺少格式版本或版本不受支持，详见[快照格式与升级](integration.zh-CN.md#快照格式与升级)。
- `journal_read_failed` 表示数据损坏、记录不一致、摘要缺失或不匹配，也可能是数据库本身读取失败。缺少摘要的日志由原版本处理。根据现有内容补算摘要，无法验证数据在此前是否已被改动。

保存时还要确认，自上次读取以来没有其他写入。日志会在写事务中核对提交序号、快照原文、最新事件和摘要。即使只改过快照的排版，原文也已不同，这次更新就会回滚。重复创建任务、首次保存时已有历史事件或续写时发现冲突，都会触发 `RuntimeExecutionInterrupted`，原因是 `journal_stale_writer`。

**同一根任务在同一时间只能由一个执行者处理。** 版本检查能防止旧状态覆盖新进度，但两个执行者可能在提交前就各自向服务发出请求。取消保存时，应用停止等待，后台事务仍可能提交。

交接写入权前，须确认原执行者已经退出，后台写入也已结束。等待一段时间或成功读取一次日志，都无法证明写入已经结束。同一进程内如果无法确认，请暂缓交接。取得写入权后，用新的 `SQLiteJournal` 实例按原根任务标识调用 `load`。对于[单项操作](execution.md#恢复调用)，沿用原身份调用 `ToolExecutor.execute`，执行器会重新读取日志。

数据库忙碌时，`load`、`read_tool_history` 和 `inspect_expired` 都会重试读取，包括 SQLite 恢复 WAL 时短暂持锁的情况。锁等待时间和任务剩余时间以先到者为准。每次把读取交给线程前，日志都会复查执行期限和取消状态，重试时也一样。超时或取消后，日志停止重试，等已提交给线程的读取释放连接，并丢弃迟到的结果。

后两个查询接口只以只读方式打开已有数据库。查询结果不能用于直接续写。要恢复执行，请用新的日志实例加载任务，取得续写需要比对的版本。

### 工具事件

如果服务已经完成写入，调用方却没有收到回执，可以用同一个 `execution_ref` 找出历次尝试。每条工具事件都和当时的快照一起提交。按下面的顺序排查，能区分引擎做过什么和服务实际完成了什么。

1. **引擎尝试过几次？** 每条 `tool_started` 都会占用一次调用机会，生成新的 `attempt_ref`。登记前就被拒绝的调用不会产生新尝试。已经登记也不一定执行过处理器。
2. **服务实际写入了吗？** 用 `execution_ref` 向服务查询。关联工具的 `job_blocked` 表示结果仍待核实。`absent_through` 记录截至哪次尝试已确认没有生效，之后的尝试仍需另查。
3. **日志里有回执吗？** 处理器正常返回时记录 `tool_completed`，还要看 `rejected` 才知道业务是否拒绝了请求。事后查到原回执时记录 `tool_reconciled`。恢复仍以最新快照为准，过期后改用[只读核实](execution.md#核实过期写入)。

如果自行实现日志，请完整保留内部字段 `payload_json` 中的三项数组。第一项是标记 `dawnray.tool.v1`，第二项保存尝试信息，第三项保存原始 JSON 对象。登记时第三项是调用内容，有业务回执时是原始回执，其余情况为空对象。分开保存可以防止回执中的同名字段覆盖执行标识。历史查询不会返回原始内容或单项操作的业务键。

调用 `dawnray_runtime.inspection.read_tool_history` 时，传入文件路径、`target`、异步回调 `authorize` 和 `timeout_seconds`。查询任务时用 `NativeTarget(root_ref=..., job_ref=...)` 指定目标，查询单项操作时用 `dawnray_runtime.identity.OperationTarget`。接口在读取前和返回每页记录前都会检查权限。取消查询后，即使回调正常返回，接口也会停止后续读取并丢弃迟到的结果。

**空页不代表读完了。** `limit` 限定每页扫描多少次根任务提交，取值 1 至 1000，默认 50。第一页确定本次查询的版本上限。即使某页没有工具事件，也请把 `next_cursor` 作为下一次查询的 `cursor`，直到它为 `None`。游标指向其他目标或版本越界时，接口会报告 `history_cursor_invalid`。

同一任务树中其他任务的事件、应用自定义事件和与工具无关的阻塞都会占用扫描范围。返回结果只包含目标任务的工具事件。根任务的提交序号有缺口时，`has_gap` 为真。旧记录若使用了不含执行标识的对象格式，`attempt` 为 `None`。

每条扫描到的记录都必须能对应到当前快照中的任务。任务标识无效、调用编号缺失、数据格式损坏、登记字段不全或尝试信息相互矛盾时，读取会报告 `journal_read_failed`。单项操作的回执事件还须与快照中的标识、计数和拒绝状态一致。某次尝试在执行前被拒绝，不能说明更早的请求也未生效。

日志只保留最新快照，所以无法逐条重算历史摘要。即使页内序号连续，也无法据此保证所有历史字段都完好。请用历史记录定位问题，不要仅凭它决定重试。

请限制已有本地目录及数据库文件的访问权限。摘要可以帮助发现意外损坏，但拥有写权限的人可以同时替换数据和摘要。快照和事件可能包含私有消息、工具参数和结果，请根据业务需要决定事件的保留期限。
