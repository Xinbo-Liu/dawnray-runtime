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

**Run only one worker per root.** These checks protect committed progress. Two live workers could still contact the same external service. Stop the old worker before handing off. A cancelled save can still commit in a background thread. Wait for pending writes to settle, then load from a new instance before deciding what to do next.

`load`, `read_tool_history` and `inspect_expired` retry busy reads, including temporary contention during WAL recovery. The lock timeout and any remaining execution budget both limit the wait. On timeout or cancellation, the journal stops retrying, waits for the active read to close its connection and discards late results. The inspection APIs open an existing database in read-only mode and never obtain a write position. For recovery, load a fresh journal instance to obtain the version needed for the next write.

### Tool events

A tool event and its snapshot share one commit. Custom journals must preserve the private `payload_json` array. It contains the tag `dawnray.tool.v1`, attempt metadata and the original JSON object. The third element holds the call at registration, the original domain receipt when one exists, or an empty object. Receipt fields cannot override the metadata. The public history projection omits both the payload and the host's business key.

`execution_ref` stays stable across retries. Each `tool_started` consumes budget and gets a new `attempt_ref`. Registration alone does not prove dispatch. A pre-registration rejection has no new attempt ID. A handler can return a business rejection at `tool_completed` — check `rejected`. External confirmation uses `tool_reconciled`. The `absent_through` count covers only attempts known to have had no effect.

Use `dawnray_runtime.inspection.read_tool_history` with an authorized `NativeTarget(root_ref=..., job_ref=...)` or an `OperationTarget` from `dawnray_runtime.identity`. Supply the file, `target`, async `authorize` and `timeout_seconds`. Access is checked before each read and again before delivery. If cancellation is still pending when the callback returns, the query stops without delivering a page.

Each page scans up to `limit` root commits (1–1000, default 50) through the first page's upper version. Pass `next_cursor` as `cursor` until it is `None`, even for empty pages. A cursor outside the original target or version range raises `history_cursor_invalid`.

Only runtime tool events for the requested job appear in the result. Other jobs, application events and blocks unrelated to tools still count toward the page window. A missing root version sets `has_gap`. An older object payload yields `attempt=None`.

Each scanned row must belong to a job in the current snapshot. An invalid job ID, missing call ID, malformed payload, incomplete registration or inconsistent attempt raises `journal_read_failed`. For a single operation, the receipt event must match the saved identity, counts and rejection status. A rejection before dispatch cannot settle an earlier unresolved attempt.

Earlier snapshots are unavailable for verifying earlier digests. A page without a gap does not prove that every historical field is intact. Never use history as permission to retry.

Protect the file and its directory. The digest detects accidental corruption. Anyone with write access could replace both the record and its digest. Snapshots and events can include private messages, tool arguments and results. Plan retention for the event history.

## 单机持久化

将上方两段代码放在同一文件中即可离线验证。第二次调用沿用数据库路径和根任务标识，重新打开日志并取回原答案，两次合计只调用一次模型。示例结束后临时数据库会自动清理，实际接入时应使用持久路径。

一个本地数据库可以保存多个任务，每次运行使用独立的 `SQLiteJournal` 实例。上例在启动时调用一次 `load`，仅在任务不存在时创建并保存初始快照。恢复任务要沿用原根标识、数据库文件和 Dawnray 版本。新任务也可以直接调用 `save`。每次保存将最新快照和一条事件放在同一事务中，操作结束后关闭连接。

### 读取失败和写入冲突

每次提交都会把 SHA-256 摘要写入 `dawnray_events.commit_digest`。摘要覆盖提交序号（`version`）、事件各字段和包含根标识的规范化 v1 快照。每个任务须保留最新快照及其对应事件，更早的事件可以归档。

`load` 在同一事务中读取快照和最新事件，核对提交序号和摘要后才返回状态。即使快照仍符合 v1 格式，改动模型在途标记或尝试次数也会使校验失败。外层 JSON 的排版和字段顺序不影响解码后的内容。

只有根任务既无快照也无事件时，`load` 才返回 `None`。读取失败会抛出 `RuntimeExecutionInterrupted`，请保留记录并停止接管。

- `journal_snapshot_unsupported` 表示缺少格式版本或版本不受支持，详见[快照格式与升级](integration.zh-CN.md#快照格式与升级)。
- `journal_read_failed` 表示数据损坏、记录不一致、摘要缺失或不匹配，或数据库读取失败。缺少摘要的日志留给写入它的原版本处理，不能根据现有内容补算摘要。

每次保存都在写事务内核对上次提交。重复插入或首次保存时已有历史事件，会触发 `RuntimeExecutionInterrupted`，原因为 `journal_stale_writer`。续写时，提交序号、快照原文、最新事件和摘要都须与上次确认的记录一致。即使读取后只改变了排版，也会触发冲突并回滚写入。

**同一根任务只允许一个执行者。** 上述检查能保护已提交的进度，两个执行者仍可能各自发出外部请求。接管前先停止原执行者。取消保存时，后台线程仍可能完成提交。等待写入结束后，用新实例重读进度再决定如何恢复。

`load`、`read_tool_history` 和 `inspect_expired` 在数据库忙碌时重试读取，包括 WAL 恢复期间的短暂占锁。等待受锁超时和剩余执行预算共同约束。超时或取消后，日志停止重试，等正在读取的连接关闭后再返回，并丢弃迟到的结果。两个查询接口只读打开已有数据库，不取得续写权。需要恢复执行时，用新的日志实例加载续写所需的版本。

### 工具事件

工具事件和快照在同一次提交中保存。自定义日志须完整保留私有 `payload_json` 数组。三项依次为标记 `dawnray.tool.v1`、尝试信息和原 JSON 对象。第三项在登记时保存调用，有领域回执时原样保存回执，其余情况为空对象。回执字段不能覆盖执行身份。历史查询结果会省略原始载荷和单操作的业务键。

重试沿用 `execution_ref`。每次 `tool_started` 都会扣除额度并生成新的 `attempt_ref`。登记无法证明已经派发，登记前拒绝也不会产生新的尝试标识。处理器返回的 `tool_completed` 可能包含业务拒绝，须检查 `rejected`。外部回查确认对应 `tool_reconciled`。`absent_through` 只覆盖已确认未生效的尝试。

使用 `dawnray_runtime.inspection.read_tool_history`，按任务传入 `NativeTarget(root_ref=..., job_ref=...)`，或用 `dawnray_runtime.identity.OperationTarget` 指定单项操作。调用时提供文件路径、`target`、异步 `authorize` 和 `timeout_seconds`。每次读取前和交付前均须核权。回调返回时若仍有未撤销的取消请求，查询会停止，不返回该页。

每页按根任务扫描 `limit` 次提交（1 至 1000，默认 50），上界固定在首屏版本。即使本页没有工具事件，也要将 `next_cursor` 作为 `cursor` 继续读取，直到它为 `None`。游标与目标不符或版本越界时报告 `history_cursor_invalid`。

结果仅包含目标任务的工具事件。其他任务、应用自定义事件和非工具阻塞仍占用分页窗口。根提交有缺口时 `has_gap` 为真。旧对象载荷缺少执行身份时 `attempt` 为 `None`。

扫描到的每一行都须归属于当前快照中的任务。任务标识无效、调用编号缺失、载荷格式损坏、登记字段不全或尝试信息矛盾时，读取会报告 `journal_read_failed`。单操作的回执事件须与快照中保存的身份、计数和拒绝状态一致。派发前的准入拒绝不能证明早先的未决尝试未生效。

早期快照没有保留，无法逐条复算历史摘要。页内序号连续也无法证明全部历史字段完好。历史信息不能作为重试依据。

请使用已有的本地目录，限制数据库文件和目录的访问权限。摘要可以发现意外损坏，拥有写权限的人仍能同时替换数据和摘要。快照和事件可能包含私有消息、工具参数和结果。请根据业务需要确定事件保留期限。
