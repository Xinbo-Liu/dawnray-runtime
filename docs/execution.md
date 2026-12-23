# A single operation in an existing application

[简体中文](#在现有应用中执行一项操作) · [SQLite](sqlite.md) · [Full runtime](integration.md)

Use `ToolExecutor` when your application chooses the next action. Give it one tool call and a stable key. In this example two independent executors read the same receipt. The handler runs once.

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
        assert result == "128 passed"
        print(result)
    assert len(calls) == 1


with TemporaryDirectory() as folder:
    asyncio.run(main(folder))
```

## Choose an identity before dispatch

Keep the journal on persistent local storage. The executor locates an operation by file, `scope` and `key`. Use a trusted scope for the tenant and service. Assign one stable key per intended action, even if the model replans it with a new call ID. Give intentional repeats distinct keys.

- Reusing an identity with a different tool or JSON payload raises `ValueError`. Keep the arguments unchanged until `execute` returns. The executor checks the original JSON at each permission check. Changing it raises `operation_arguments_changed`.
- Allow one active worker per operation. Forward the stable execution reference passed to `invoke` as the provider's idempotency key when the provider enforces it.
- The [LangChain adapter](../integrations/langchain/README.md#operation-identity) also includes the thread ID by default. A cross-thread handoff requires explicit business identity.

## Recover a call

| Stored state                              | Entry point                                    | Effect                                                                    |
|-------------------------------------------|------------------------------------------------|---------------------------------------------------------------------------|
| Unconfirmed and still within the deadline | `execute(..., reconcile=...)`                  | May record evidence or retry under the original policy and budget         |
| Unconfirmed at or past the deadline       | [`inspect_expired`](#inspect-an-expired-write) | Reports the observed outcome without changing the journal                 |
| Completed, including after expiry         | `execute(...)` with the original identity      | Returns the saved receipt after access checks without calling the handler |

Have `invoke(reference)` return text, including serialized JSON if needed. If the service outcome is uncertain, raise an exception. Before handing off, wait for the original worker and any background writes to finish. A cancelled wait does not tell you whether a receipt was saved. When using `execute` again, keep the journal, `scope`, `key`, tool and arguments unchanged.

1. A completed operation returns its stored receipt after any configured access checks.
2. An uncertain call can retry automatically only if both the original and current policies allow `safe_retry` and time and attempts remain.
3. For a blocked call, each invocation of `execute` can call the optional read-only `reconcile(reference)` once. It can return the original text, `None` if the evidence is inconclusive, or `NotApplied()` if the provider guarantees that all previous attempts had no effect and cannot complete later. This last result permits one new attempt.
4. If the outcome remains unresolved, catch `ToolOutcomeUnknown` and use its `execution_ref` to check the provider. Never switch keys to bypass an unresolved write, storage conflict or deadline.

If an enclosing [run stops](integration.md#cancellation-and-nested-calls) during verification, a late result cannot trigger a save or retry. Cancellation does not interrupt [deadline finalization](integration.md#when-the-run-reaches-its-deadline) once the engine has confirmed expiry. Wait for the original worker and background writes to finish, then reload the journal. If the operation is still blocked and time remains, supply `reconcile` again.

Cancel the task awaiting `execute` to stop the operation. If `authorize`, `invoke` or `reconcile` receives `asyncio.CancelledError`, finish cleanup within a bounded time and re-raise the original exception. Once the executor has forwarded cancellation to an access check, its deadline cannot cancel that check a second time. Cancelling only a callback's own wait and returning normally can look like success. Cancellation alone never justifies returning `NotApplied()`.

## Validate input and authorize delivery

The optional synchronous `validate()` checks current input before each attempt, including retries after `NotApplied()`. Keep it free of side effects. If validation fails, the executor registers no new attempt. Reading a saved result or verifying an uncertain operation skips this check.

Supply an async `authorize()` to enforce current access to the target and the full receipt. Return `None` on success and raise on denial. Any other return value, including a boolean, raises `PermissionError`. The callback can run repeatedly. Check access at the service as well.

- **Before reading.** The executor checks access before looking up the operation or comparing stored arguments. If this check reaches its own limit first, it reports `authorization_timeout`. An enclosing execution budget also bounds the journal read. A read error stops recovery.
- **Before dispatch.** A registered attempt counts even if authorization prevents dispatch. If an approval lookup times out and the journal confirms `tool_not_dispatched`, retry with the same identity while time and attempts remain. Earlier uncertain writes still need verification. Once the handler starts, even a permission error can follow a successful write.
- **Before delivery.** The executor checks access again, even before reporting an unknown outcome. The pre-read and delivery checks each get `delivery_timeout_seconds`, which defaults to the configured operation timeout. If the final check reaches its own limit first, the executor reports `delivery_timeout`. If the operation expires first and the outcome is still unknown, it reports `deadline_exhausted`.

**The timeout reason and the decision to retry answer different questions.** If an authorization callback tries a fallback and still misses its deadline, the executor reports the first runtime timeout in that callback. A successful fallback leaves later checks unaffected. To decide whether to retry, use the original deadline and the journal's evidence of dispatch.

Set the operation deadline and limits with `RuntimeConfiguration` at first use. Recovery, lookup and saving evidence share that deadline. If `validate` or `invoke` raises an ordinary error while the run still has time, `execute` propagates it. If the [run has already expired](integration.md#when-the-run-reaches-its-deadline), the usual result is `deadline_exhausted`. An earlier runtime timeout in that callback or an interruption while saving the blocked state can change the reported error. A timed-out save can still commit. Wait for the writer to finish and reload the journal.

An enclosing timeout can stop a run while the operation itself still has time. In that case, a call marked `safe_retry` remains eligible for the usual checks on the next run. If the operation expires with an unknown outcome, use `inspect_expired` with separate read permission. Supplying `reconcile` cannot extend the deadline.

If the operation expires while the engine waits for the journal to confirm the receipt, `execute` normally reports `deadline_exhausted`. If execution or reconciliation has already returned a receipt and the operation expires during the final access check, it reports `delivery_timeout`. The executor checks the original deadline again after authorization. In both cases, a confirmed receipt stays in the journal. A later authorized call with the same identity can read it without running the tool again.

## Inspect an expired write

A run can exhaust its monotonic time budget before the system clock reaches the snapshot's `deadline_unix`. Even after `deadline_exhausted`, `inspect_expired` may raise `ValueError("operation_not_expired")` before calling `lookup`. Wait until the stored deadline and repeat the read-only check.

The comment below is a separate write from the read example above. Use the exact file, trusted scope, key, tool and arguments from the original write. Stop the worker and wait for pending commits. The example defines a function that requires an async read permission check and an independent read-only provider lookup.

```python
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import inspect_expired


async def check_comment(path, authorize_read, lookup):
    return await inspect_expired(
        path, target=OperationTarget(scope="acme/review", key="pr-42/summary",
                                     tool="post_summary", arguments={"check": "tests"}),
        authorize=authorize_read, lookup=lookup, timeout_seconds=10,
    )
```

The service lookup receives the original execution reference. Return a nonempty external ID for a unique matching write, `NotApplied()` only for definitive absence including late effects, or `None` for uncertainty. The observation reports `applied`, `not_applied` or `unknown` at one commit version. It does not authorize another attempt, record a receipt or release dependent work. A submitted job ID proves acceptance, not later completion.

Check access to the target and the external ID on each authorization. An optional `expected_attempt_ref` pins a specific attempt. One `timeout_seconds` window bounds authorization, storage reads and lookup, subject to any shorter enclosing budget. Exhausting the window raises `inspection_timeout`. Provider exceptions propagate separately. A changed commit or snapshot text raises `inspection_stale`. Read again before drawing conclusions.

Cancel the task awaiting `inspect_expired` to stop the query. Even if authorization has just succeeded, the runtime starts no further reads or service lookups and discards late results. Callbacks should re-raise `CancelledError`. Handling an unrelated error in a task group does not cancel the query. See [history and storage](sqlite.md#tool-events).

## 在现有应用中执行一项操作

如果应用已经确定下一步要调用的工具，可以用 `ToolExecutor` 单独执行这一步。上例先后创建两个执行器，两次都读到了 `128 passed`，而处理器 `read` 只运行了一次。第二个执行器直接取回了第一个执行器保存的结果。

### 如何识别同一项操作

执行器通过日志文件、`scope` 和 `key` 定位操作。请把日志放在持久目录中，由应用根据可信配置确定 `scope`，将不同租户和服务的记录分开。

分配 `key` 的依据是两次请求是否代表同一个业务动作。模型重新规划时，即使换了调用编号，只要仍在处理同一项操作，就沿用原键。若用户明确要求再次执行，请分配新键。

- 同一个键在同一范围内只能对应同一个工具和同一份 JSON 参数，否则会触发 `ValueError`。在 `execute` 返回前也请保持参数不变。执行器每次检查权限时都会与原 JSON 比对，发现改动就报告 `operation_arguments_changed`。
- 应用要保证同一时间只有一个执行者处理这项操作。如果服务支持幂等键，就把 `invoke` 收到的执行标识传给它。这样，即使需要重试，服务也能识别出原请求。
- [LangChain 适配器](../integrations/langchain/README.md#中文说明)默认还会区分线程。要让另一个线程接手同一项操作，请显式启用业务模式。

### 恢复调用

`invoke(reference)` 成功时应返回文本，必要时可将 JSON 序列化后返回。如果无法确认服务是否已完成操作，请抛出异常。取消等待后，回执仍可能写入日志。交接前请先确认原执行者已经退出，后台写入也已结束。

| 日志里有什么                     | 接下来调用什么                               | 能得到什么                                               |
|----------------------------------|----------------------------------------------|----------------------------------------------------------|
| 还没有确认结果，操作仍在有效期内 | 沿用原参数调用 `execute(..., reconcile=...)` | 可以保存查到的回执，或在原策略和剩余次数、时间允许时重试 |
| 还没有确认结果，操作已经到期     | [`inspect_expired`](#核实过期写入)           | 只报告查到的结果，日志保持不变                           |
| 已经有了回执，即使操作已到期     | 沿用原参数调用 `execute(...)`                | 通过权限检查后直接返回原回执，处理器不会再执行           |

恢复时，请打开原日志，沿用原来的 `scope`、`key`、工具和参数。如果结果未知，只有原计划和当前策略都允许 `safe_retry`，而且还有时间和尝试次数，执行器才会自动重试。

若操作已因结果未知而阻塞，可以向 `execute` 提供只读回调 `reconcile(reference)`。每次执行 `execute` 最多调用一次这个回调。以发布评论为例，应用应根据服务返回的记录作出以下判断。

- 查到原评论时，返回与处理器正常执行时相同的回执文本。
- 暂时查不到评论，或无法确定哪条评论对应原请求时，返回 `None`。
- 只有服务能保证此前的请求均未生效且今后也不会生效，才返回 `NotApplied()`。执行器据此允许再尝试一次。

核实期间如果[上层执行停止](integration.zh-CN.md#取消执行与嵌套调用)，执行器不会保存迟到的结果，也不会据此重试。如果引擎已确认到期，随后取消也不会中断[到期收尾](integration.zh-CN.md#整轮执行到期后)。请等原执行者退出、后台写入结束，再重读原记录。如果操作仍然阻塞且尚未到期，请再次提供 `reconcile`。

要停止本次操作，请取消正在等待 `execute` 的任务。`authorize`、`invoke` 或 `reconcile` 收到 `asyncio.CancelledError` 后，应在有限时间内完成必要的清理，再重新抛出原异常。执行器向授权回调传递取消后，即使授权期限随后到达，也不会再次打断这次清理。若只取消回调内部的等待，回调却正常返回，执行器可能将其视为成功。仅凭取消无法确认服务是否执行了请求，不能据此返回 `NotApplied()`。

结果仍不明确时，捕获 `ToolOutcomeUnknown`，用异常中的 `execution_ref` 继续向服务核实。更换业务键会让执行器将原请求视为新操作，因此不能用换键来绕过未确认的写入、存储冲突或截止时间。

### 校验输入与检查权限

可选的同步回调 `validate()` 会在每次登记尝试前校验当前输入，包括安全重试和 `NotApplied()` 后的再次执行。校验过程应避免副作用。校验失败时，执行器不会登记新的尝试。读取或核实已有回执时，无需重新校验输入。

访问权限可能在等待期间改变。可通过异步回调 `authorize()` 检查当前调用方能否访问目标资源并读取完整回执。允许时只返回 `None`，拒绝时抛出异常。返回布尔值或其他值都会触发 `PermissionError`。这个回调可能执行多次，业务服务也要自行检查权限。

- **读取日志前**，执行器先检查权限，再查找操作或比对已保存的参数。这次检查自身的时限先到时，执行器报告 `authorization_timeout`。如果上层任务也有时限，读取日志必须在该时限内完成。读取失败就停止恢复。
- **调用工具前**，即使授权未通过，已登记的尝试仍会计数。例如，查询审批记录超时后，如果日志已通过 `tool_not_dispatched` 确认本次没有派发，且时间和次数仍有余量，就可以用原键重试。更早的写入若结果不明，仍须核实。处理器一旦启动，即使随后报告权限错误，服务也可能已经完成写入。
- **返回结果前**，即使结果仍然未知，执行器也会再次检查权限。读取前和返回前的检查分别计时，时限均由 `delivery_timeout_seconds` 指定，默认采用配置的操作时限。若最后一次权限检查先达到自身时限，执行器报告 `delivery_timeout`。若操作先到期且结果仍未知，则报告 `deadline_exhausted`。

**超时原因说明哪一步先到期，能否重试还要看原期限和派发记录。** 例如，授权回调在查询超时后改用备用检查，直到本次授权到期仍未返回，执行器会报告最早的查询超时。若备用检查按时通过，后续检查不受影响。

首次调用时，用 `RuntimeConfiguration` 设置操作时限和尝试次数。恢复、查询服务和保存核实结果都不会延长原期限。`validate` 或 `invoke` 抛出普通异常时，若本轮仍有时间，`execute` 会把原异常传给调用方。若[整轮执行已经到期](integration.zh-CN.md#整轮执行到期后)，通常会收到 `deadline_exhausted`。若同一回调中有更早的运行时超时，则报告该超时。若保存阻塞状态时发生中断，调用方会收到相应的中断异常。即使保存超时，写入仍可能成功。请等写入结束后重新读取日志。

如果只是上层调用先到期，原操作仍有时间，下次执行时会重新判断标记为 `safe_retry` 的调用能否重试。操作到期后若结果仍未知，请单独检查读取权限，改用 `inspect_expired` 查询。提供 `reconcile` 也不会延长原期限。

如果引擎等待日志确认回执时操作到期，`execute` 通常报告 `deadline_exhausted`。如果执行或核实已经返回回执，操作在最后一次权限检查期间到期，则报告 `delivery_timeout`。即使授权通过，执行器也会复查操作的原截止时间。两种情况下，日志都会保留已确认的回执。下次用原键调用并通过授权后，执行器会直接读取回执，无需再次调用工具。

### 核实过期写入

运行时用单调时钟限制本轮等待，`inspect_expired` 则按系统时间核对快照中的截止时间（`deadline_unix`）。因此，即使已经收到 `deadline_exhausted`，立即核实也可能遇到 `ValueError("operation_not_expired")`。此时接口尚未调用 `lookup`，请等到原操作到期后再做只读核实。

上方的 `check_comment` 查询的是另一次发布评论的操作，和开头读取测试结果的示例彼此独立。先等原执行者退出、后台写入结束，再用发布时的文件、可信作用域、业务键、工具和参数定位这条评论。要核对某一次尝试，还可以传入 `expected_attempt_ref`。

把两个异步回调传给查询函数。`authorize_read` 每次都要确认调用方有权访问目标资源、查看外部编号，允许时只返回 `None`。`lookup` 用原执行标识向服务查询，不能修改服务中的记录。

- 仅有一条评论与标识匹配且正文相符时，返回非空的评论编号。查询结果的 `status` 为 `applied`。
- 服务确认所有尝试均未生效且今后也不会生效时，返回 `NotApplied()`，对应 `not_applied`。
- 暂时查不到评论或存在多条候选记录时，返回 `None`，对应 `unknown`。

结论只反映查询时能够确认的事实。例如，查询任务提交时取得的受理编号只能证明服务接受了任务，无法说明任务是否已经完成。无论查询结果如何，执行器都不会补写回执、准许重试或启动后续步骤。

授权、读取数据库和查询服务共用 `timeout_seconds`。上层任务先到期时，查询也随之到期。若查询前后的提交版本或快照原文发生变化，接口会报告 `inspection_stale`，请重新读取后再判断。查询超时会报告 `inspection_timeout`，服务本身抛出的异常则原样传给调用方。

要停止查询，请取消正在等待 `inspect_expired` 的任务。即使授权刚刚通过，接口也不会再读取日志或查询服务，迟到的结果会被丢弃。授权和查询回调收到 `CancelledError` 后应重新抛出。回调自行处理任务组里的其他错误，不会取消这次查询。排查时还可以[查看同一操作的历史记录](sqlite.md#工具事件)。
