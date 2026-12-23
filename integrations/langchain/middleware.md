# LangChain middleware

Use this adapter for independent calls inside `create_agent`. The agent can dispatch siblings in parallel. To stop a later action until an earlier write is verified, use the [serial graph node](README.md).

In a fresh Python 3.12+ environment, install both packages from the repository root. See [installation](README.md#installation) for published packages.

```sh
python -m pip install . ./integrations/langchain
```

```python
from langchain.agents import create_agent
from langchain_dawnray.middleware import RecoveryMiddleware

def build_agent(model, tools, checkpointer, lookup, *, journal, authorize, **identity):
    return create_agent(
        model, tools=tools, checkpointer=checkpointer,
        middleware=[RecoveryMiddleware(
            journal=journal,
            recovery={"read_check": "safe_retry"},
            reconcile=lookup,
            authorize=authorize,
            **identity,
        )],
    )
```

Invoke the agent asynchronously with a stable, tenant-scoped `configurable.thread_id`, a durable checkpointer and `durability="sync"`. Finish approval and argument selection before saving the plan. Place `RecoveryMiddleware` last among tool wrappers. It checks the incoming call against the saved JSON, including the distinction between `true` and `1`. A downstream handler can change arguments, retry or hide a failed write beyond the hook's control. Use a handler that returns one successful JSON-compatible reply per call and propagates failures.

The [node guide](README.md#recover-a-write) covers recovery callbacks. Choose policies for a tool with multiple operations via `recovery=lambda req: "safe_retry" if req.tool_call["name"] == "review" and req.tool_call["args"].get("action") == "read" else "block_unknown"`. Blindly retrying a write after a lost reply can duplicate it.

Use the same persistent journal, such as `journal="calls.db"`, on restart. For thread-local recovery this example takes `authorize=check_access`. A stable key alone stays within the thread. For one action across threads, pass [`**business_options(tenant, repo, operation_id, check_access)`](README.md#operation-identity) to `build_agent`. Those options already include `authorize`. Serialize operations with the same identity even when other calls run in parallel.

An expired write can be [inspected from its original checkpoint](README.md#inspect-an-expired-write) without running the agent or its other tools.

## Offline example

Run the middleware tests from the repository root after installation. They use `create_agent` with a local model and a real tool. An interrupted read keeps its execution ID. An uncertain write waits for confirmation and returns the original comment ID without posting again.

```sh
python -m unittest discover -s integrations/langchain/tests -p test_middleware.py -v
```

## 中文说明

某项写入的结果尚未确认时，中间件可以暂停这一项调用，但无法撤回已经并行发出的其他请求。因此只有相互独立的操作才适合并行执行。如果后一步必须等前一步确认，请使用[串行工具节点](README.md#中文说明)。

在仓库根目录按上方命令安装核心包和适配器，再运行离线测试。恢复时请沿用原日志。默认模式下，即使业务键相同，另一个线程也无法取走原回执。需要跨线程接手时，请使用[业务身份配置](README.md#恢复与交接)。该配置已经包含 `authorize`，传给 `build_agent` 时无需重复指定。即使其他调用可以并行，同一项操作仍须等原执行者退出后才能交接。

先完成审批和参数选择，再保存计划。将 `RecoveryMiddleware` 放在 `create_agent` 工具包装器列表的最后，通过 `ainvoke` 或 `astream` 调用。中间件会比对实际调用和计划中的 JSON，连 `true` 和 `1` 也会区分。如果后续处理器再改写参数、自行重试或隐藏写入失败，日志就无法准确反映服务收到了什么。

同一工具支持多种操作时，可传入一个按操作选择恢复策略的函数。写入是否成功要以外部服务的可信记录为准。操作到期后可从[原检查点只读核实](README.md#核实过期写入)，无需启动智能体或运行其他工具。
