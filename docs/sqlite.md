# SQLite journal

[Integration guide](integration.md) · [简体中文](#单机持久化)

Use one local database file for many jobs. Give each new job a unique root ID. On restart, open a fresh journal for the same ID and pass the recovered snapshot and that journal to the engine.

```python
from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import RuntimeEvent


async def review(*, model, tools, authorization):
    journal = SQLiteJournal("reviews.db")
    root = "review-42"
    state = await journal.load(root)
    if state is None:
        state = RuntimeConfiguration().start(root, "Summarize the CI checks.")
        await journal.save(state, RuntimeEvent("accepted", root))
    return await RuntimeEngine(
        state, model=model, tools=tools, journal=journal, authorization=authorization,
    ).run()
```

A journal instance follows one root, including its children. Call `load` once at the start. For a new root, you can also save directly. Each save updates the latest snapshot and appends one event in the same transaction. Each operation closes its own connection. Use a persistent local file, an existing parent directory and the Dawnray version that saved the snapshot.

**Run only one worker per root.** A stale version or a duplicate initial insert raises `RuntimeExecutionInterrupted`. The version check protects committed progress, but cannot prevent two live workers from contacting an external service. Stop the old worker before handing off. A cancelled save can still commit in a background thread. Wait for pending writes to settle, then load from a new instance before deciding what to do next.

If the caller has bound an execution budget, `load` uses the remaining time while waiting for a file lock. On timeout or cancellation, it stops retrying and lets any active query close its connection before returning. It discards late results. Start with a fresh journal instance to read the version needed for the next write.

Protect the file and its directory. Snapshots and events can include private messages, tool arguments and results. Plan retention for the event history.

## 单机持久化

一个本地数据库可以保存多个任务，每次运行使用独立的 `SQLiteJournal` 实例。上例在启动时调用一次 `load`，仅在任务不存在时创建并保存初始快照。恢复任务要沿用原根标识、数据库文件和 Dawnray 版本。新任务也可以直接调用 `save`。每次保存将最新快照和一条事件放在同一事务中，操作结束后关闭连接。

**同一根任务只允许一个执行者。** 重复插入或版本冲突会触发 `RuntimeExecutionInterrupted`。版本检查能保护已提交的进度，无法撤回已发出的外部请求。接管前先停止原执行者。取消保存时，后台线程仍可能完成提交。等待写入结束后，用新实例重读进度再决定如何恢复。

如果调用方绑定了执行预算，`load` 等待文件锁时沿用剩余时间。超时或取消后，日志停止重试，等正在读取的连接关闭后再返回，并丢弃迟到的结果。用新实例重新读取，取得续写所需的版本。

请使用已有的本地目录，限制数据库文件和目录的访问权限。快照和事件可能包含私有消息、工具参数和结果。请根据业务需要确定事件保留期限。
