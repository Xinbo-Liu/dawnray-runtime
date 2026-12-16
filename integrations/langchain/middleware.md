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

在仓库根目录按上方命令安装核心包和适配器，再运行离线测试。默认模式下，稳定业务键只在线程内生效。同一操作跨线程接手时，使用[业务身份配置](README.md#operation-identity)。该配置已包含 `authorize`，传给 `build_agent` 时无需重复指定。恢复时沿用同一份日志，同一身份的操作仍须串行交接。

在保存计划前完成审批和参数选择。在 `create_agent` 的工具包装器中将 `RecoveryMiddleware` 放在最后，通过 `ainvoke` 或 `astream` 调用。它会按保存的 JSON 核对传入调用，区分 `true` 和 `1`。后续处理器不得改写参数、自行重试或隐藏写入失败。

中间件按单个工具调用处理恢复，无法撤回已并行发出的其他请求。前一步的结果决定能否执行下一步时，请使用[串行工具节点](README.md)。同一工具包含多个操作时，可传入按操作选择策略的函数。对写入结果的核实应以外部服务的可信记录为准。过期后可从[原检查点只读核实](README.md#核实过期写入)，无需运行智能体或其他工具。
