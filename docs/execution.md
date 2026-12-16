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

Have `invoke(reference)` return text, including serialized JSON if needed, and raise if the outcome is uncertain. The first exception reaches the caller. Once the worker stops, call `execute` with the same journal, identity, tool and arguments.

1. A completed operation returns its stored receipt after any configured access checks.
2. An uncertain call can retry automatically only if both the original and current policies allow `safe_retry` and time and attempts remain.
3. For a blocked call, the optional read-only `reconcile(reference)` callback can return the original text, `None` if the evidence is inconclusive, or `NotApplied()` if the provider guarantees that all previous attempts had no effect and cannot complete later. This last result permits one new attempt.
4. If the outcome remains unresolved, catch `ToolOutcomeUnknown` and use its `execution_ref` to check the provider. Never switch keys to bypass an unresolved write, storage conflict or deadline.

## Validate input and authorize delivery

The optional synchronous `validate()` checks current input before each attempt, including retries after `NotApplied()`. Keep it free of side effects. A validation error propagates before registration. Reading a saved result or verifying an uncertain operation skips this check.

Supply an async `authorize()` to enforce current access to the target and the full receipt. Return `None` on success and raise on denial. Any other return value, including a boolean, raises `PermissionError`. The callback can run repeatedly. Check access at the service as well.

- **Before reading.** The executor checks access before looking up the operation or comparing stored arguments. A timeout reports `authorization_timeout`. An enclosing execution budget also bounds the journal read. A read error stops recovery.
- **Before dispatch.** A registered attempt counts even when authorization prevents dispatch. Once the journal confirms that the handler never ran, the same identity can be used within the remaining limits. Earlier uncertain attempts still need verification. After the handler starts, even a permission error can follow a successful write.
- **Before delivery.** The executor checks access again. A timeout reports `delivery_timeout`. The pre-read and delivery checks each get `delivery_timeout_seconds`, which defaults to the configured operation timeout. A result produced during this call must also fit the remaining operation time. A previously completed receipt can still be read after that deadline.

Set the deadline and limits with `RuntimeConfiguration` at first use. Recovery preserves them, including the time for provider lookup and saving evidence. A timed-out write can still commit. Wait for it to settle and reload the journal. For expired pending writes, use `inspect_expired` with separate read permission. It never resumes the task.

## Inspect an expired write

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

Authorization and lookup callbacks should propagate `CancelledError`. If a callback returns while cancellation is pending, the query stops and discards the result. See [history and storage](sqlite.md#tool-events).

## 在现有应用中执行一项操作

应用已经决定下一步动作时，可以用 `ToolExecutor` 执行一次工具调用。上例的两个执行器共用同一份日志和业务身份。两次都能读到结果，处理器只执行一次。

### 分配业务身份

将日志放在持久目录中。执行器通过日志文件、`scope` 和 `key` 定位操作。用可信的作用域隔离租户和服务，每个业务动作分配一个稳定的键。模型重新规划同一动作时可以更换调用编号，有意重复的动作则应使用新键。

- 同一身份更换工具或 JSON 参数会触发 `ValueError`。操作返回前请保持参数不变。执行器每次检查权限时都会比对原始 JSON，发现改写会报告 `operation_arguments_changed`。
- 同一操作只允许一个活动执行者。如果服务支持幂等键，可传入 `invoke` 收到的稳定执行标识，由服务端去重。
- [LangChain 适配器](../integrations/langchain/README.md#中文说明)默认还会纳入线程标识，跨线程接手须显式启用业务模式。

### 恢复调用

| 已保存的状态                   | 调用入口                           | 结果                                   |
|--------------------------------|------------------------------------|----------------------------------------|
| 尚未确认，仍在有效期内         | `execute(..., reconcile=...)`      | 可按原策略和剩余额度保存证据或重试     |
| 尚未确认，已到达或超过截止时间 | [`inspect_expired`](#核实过期写入) | 只报告观察结果，日志保持不变           |
| 已完成，包括已过期的操作       | 使用原身份调用 `execute(...)`      | 核权后返回已保存的回执，不再调用处理器 |

`invoke(reference)` 成功时返回文本，也可返回序列化后的 JSON。结果不确定时抛出异常。首次异常会传给调用方。等原执行者停止后，用相同的日志、身份、工具和参数再次调用 `execute`。

1. 操作已完成时，通过配置的权限检查后，返回已保存的回执。
2. 结果未知时，只有原计划和当前策略都允许 `safe_retry`，且剩余时间和次数足够，才能自动重试。
3. 调用阻塞时，可提供只读回查函数 `reconcile(reference)`。确认成功后返回原始文本，证据不足则返回 `None`。仅当服务保证此前所有尝试均未生效且不会迟到生效时，才返回 `NotApplied()`，允许一次新尝试。
4. 仍无法确认时，捕获 `ToolOutcomeUnknown`，用异常的 `execution_ref` 向服务方核实。切勿更换业务键绕过未决写入、存储冲突或截止时间。

### 校验输入与检查权限

可选的同步回调 `validate()` 在每次登记尝试前校验当前输入，包括安全重试和 `NotApplied()` 后的再次执行。校验过程应避免副作用。校验异常直接传给调用方。读取或核实回执时跳过此项校验。

可通过异步回调 `authorize()` 检查当前主体对目标资源和完整回执的访问权限。通过时只返回 `None`，拒绝时抛出异常。返回布尔值或其他值会触发 `PermissionError`。回调可能执行多次，业务服务也要检查访问权限。

- **读取前。** 执行器先检查权限，再查找操作或比较已保存的参数。检查超时报 `authorization_timeout`。上层执行预算也限制读取日志的时间。读取失败时停止恢复。
- **派发前。** 即使授权失败，已登记的尝试仍占用一次额度。日志确认处理器未执行后，可在剩余额度内用原身份继续。更早的未决尝试仍需核实。处理器启动后，即使抛出权限错误，也可能已经完成写入。
- **交付前。** 再次检查权限，超时报 `delivery_timeout`。读取前和交付前分别使用 `delivery_timeout_seconds`，默认采用配置的操作时限。本次执行或核实得到的结果还受原操作剩余期限约束。原先已完成的回执在过期后仍可授权读取。

首次调用时用 `RuntimeConfiguration` 设置时限和额度。恢复沿用原期限，回查外部服务和等待保存证据也受其约束。调用超时后，底层写入仍可能完成。等写入结束再重读日志。操作已过期且写入仍未决时，可通过独立授权的 `inspect_expired` 只读核实。

### 核实过期写入

上方 `check_comment` 演示另一项评论写入，与开头的检查结果读取示例相互独立。查询时必须使用该写入原有的文件、可信作用域、业务键、工具和参数。原执行者退出且后台写入结束后，传入异步读取授权和服务方只读回查函数。授权须覆盖目标资源和外部编号，每次通过只返回 `None`。可传 `expected_attempt_ref` 限定原尝试。

回查使用原执行标识。唯一且内容匹配时返回非空外部编号，明确所有尝试均未生效且不会迟到生效时返回 `NotApplied()`，暂时查不到或存在歧义时返回 `None`。观察结果的 `status` 依次为 `applied`、`not_applied` 或 `unknown`。若查的是任务提交，受理编号只证明已受理。任何结论都不会补录回执、允许重试或唤醒下游。

授权、读库和外查共用 `timeout_seconds`，上层预算更短时沿用上层截止。前后提交或快照原文不一致时报告 `inspection_stale`，须重新读取。查询时限耗尽报告 `inspection_timeout`，服务错误单独传播。

授权和回查函数应向上传播 `CancelledError`。回调返回时若仍有未撤销的取消请求，查询会停止并丢弃结果。参见[历史记录与存储](sqlite.md#工具事件)。
