# A single operation in an existing application

[简体中文](#在现有应用中执行一项操作) · [SQLite](sqlite.md) · [Full runtime](integration.md)

Use `ToolExecutor` when your application already chooses the next action. Pass it one tool call and a stable key. The runtime applies the same validation, authorization, limits and recovery rules it uses for model requests.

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

## Choose an identity before dispatch

Keep the journal on persistent local storage. Use a host-controlled scope for the tenant and service, and a durable key for the intended business operation. A new model call ID can name the same business action. A second intentional action needs a new key even if all arguments match. Reusing a key with a different tool or JSON payload raises `ValueError`. Only one active owner may use a key. Forward the stable reference passed to `invoke` as the provider's idempotency key where supported. The provider must enforce it.

On success return text, including serialized JSON if needed. On uncertainty raise an exception. The first error propagates. After the worker stops, call `execute` with the same file, scope, key, tool and arguments.

- Completed results are reusable. Provide an async `authorize()` that raises on denial. Enforce access on the resource too. The callback can run repeatedly, including before a saved result is returned.
- `safe_retry` allows another attempt if the original and current policies agree and budget remains. Use it only if repetition is safe. A change to a more permissive policy cannot unlock a blocked call.
- Otherwise catch `ToolOutcomeUnknown`. Use its `execution_ref` to inspect the provider. An optional read-only `reconcile(reference)` returns the original text if confirmed, `None` if uncertain, or `NotApplied()` only if the provider guarantees that no prior attempt has taken or can take effect. This last case permits one new attempt.
- Configure `RuntimeConfiguration` at first use to set the operation's deadline and limits. Recovery preserves them. An expired request cannot be reopened. Check the provider separately. Never change the key to bypass a deadline, a storage conflict or an unresolved write.

### Validation and delivery

Use the optional synchronous `validate()` to check the current input before each attempt. This includes a safe retry and a new attempt after `NotApplied()`. If validation raises, the caller receives that error and the journal keeps its last confirmed state. Keep the check free of side effects.

Reading a saved result or looking up an uncertain operation skips `validate()`. Both paths still check access. A change to the current input rules therefore leaves earlier receipts available.

Keep `authorize()` free of business actions. If it raises before the handler starts, the original exception reaches the caller. Once the journal records that the attempt never reached the handler, the same key can be used again under the remaining limits. Each registered attempt counts toward the tool limit. An earlier uncertain attempt still needs verification. Once the handler starts, even a permission error can follow a successful write.

An enclosing execution budget also limits the initial journal read. Once loaded, the original operation deadline covers the provider lookup and the wait to save its result. A write may finish after the caller times out. Let the previous writer finish, then reload the journal using the same key.

Set `delivery_timeout_seconds` on `ToolExecutor` to bound the final permission check. It defaults to the configured operation timeout. The first delivery also respects the remaining operation budget. A saved receipt can be read later with a fresh authorization check under the delivery limit. A `delivery_timeout` leaves the saved receipt intact. Read it with the same scope and key.

## 在现有应用中执行一项操作

已有工作流负责规划时，把工具调用和稳定的业务键交给 `ToolExecutor`。参数校验、授权、额度和恢复规则都与原生引擎一致。上例提交两次，实际只读取一次。将日志放在持久目录中，并确保同一业务键只有一个活动执行者。

用宿主提供的 `scope` 隔离租户和服务，用 `key` 识别业务动作。同一动作重新规划时可复用业务键，刻意重复的动作应分配新键。换工具或修改参数后复用同一键会被拒绝。若服务端支持幂等，可将 `invoke` 收到的稳定执行标识传给它。授权回调可能执行多次，拒绝时抛出异常，外部资源仍需自行核权。

可选的同步回调 `validate()` 在每次登记尝试前检查当前输入，包括安全重试和 `NotApplied()` 后的再次执行。校验异常会直接返回给调用方，日志保留此前确认的状态。校验过程应避免产生副作用。

读取已有回执或向外部服务核实结果时，只核对当前权限，跳过 `validate()`。即使校验规则变化，已有回执仍然可读。

`authorize()` 只检查权限。若它在工具执行前抛出异常，调用方会收到原异常。日志确认本次未派发后，可在剩余额度内用原键继续。每次登记尝试都会占用一次工具额度，更早的未决尝试仍需核实。工具开始执行后，即使抛出权限错误，也可能已经完成了写入。

如果上层设置了执行预算，首次读取日志也受该预算约束。读取后，回查外部服务和等待保存回执共用原操作期限。调用超时后，底层写入仍可能完成。等原写入结束，再用原键读取日志。

在 `ToolExecutor` 上设置 `delivery_timeout_seconds` 可以限制交付结果前的核权等待时间，默认采用配置的操作时限。首次交付还受原操作剩余期限约束。读取已保存的回执时，核权有单独的等待期限。出现 `delivery_timeout` 后，使用相同标识重新读取即可，已提交的回执仍然有效。

首次异常向调用方传播。原执行者停止后再用相同参数恢复。默认遇到未确认的写入会抛出 `ToolOutcomeUnknown`。调用方可提供只读回查函数 `reconcile`。已确认写入则返回原始文本，无法确认则返回 `None`。只有服务端确认所有旧请求都没有生效且不会迟到生效时，才返回 `NotApplied()` 允许一次新尝试。仅对可安全重复的操作启用 `safe_retry`。恢复沿用原期限和额度，任务过期后需在应用外核对，切勿通过更换业务键再次派发。
