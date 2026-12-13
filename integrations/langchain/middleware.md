# LangChain middleware

Use this adapter for independent calls inside `create_agent`. The agent can dispatch siblings in parallel. To stop a later action until an earlier write is verified, use the [serial graph node](README.md).

```python
from langchain.agents import create_agent
from langchain_dawnray.middleware import RecoveryMiddleware

def build_agent(model, tools, checkpointer, lookup, check_access):
    return create_agent(
        model, tools=tools, checkpointer=checkpointer,
        middleware=[RecoveryMiddleware(
            journal="calls.db",
            recovery={"read_check": "safe_retry"},
            reconcile=lookup,
            authorize=check_access,
        )],
    )
```

Invoke the agent asynchronously with a stable, tenant-scoped `configurable.thread_id`, a durable checkpointer and `durability="sync"`. Put approval and argument selection before the protected step. Avoid middleware that retries a tool internally, replaces arguments or converts transport failures to routine results. The hook requires the original persisted call and single successful JSON-compatible tool replies.

The [node guide](README.md#recover-a-write) covers recovery callbacks and identity. Choose policies for a tool with multiple operations via `recovery=lambda req: "safe_retry" if req.tool_call["name"] == "review" and req.tool_call["args"].get("action") == "read" else "block_unknown"`. Bind a business key when the same external operation may be replanned. Blindly retrying a write after a lost reply can duplicate it.

## Offline example

After [installation](README.md#installation), run this command from the repository root. It uses `create_agent` with a local model and a real tool. An interrupted read keeps its execution ID. The write waits for confirmation and returns the original comment ID without posting again.

```sh
python -m unittest discover -s integrations/langchain/tests -p test_middleware.py -v
```

## 中文说明

在 `create_agent` 的中间件列表中加入 `RecoveryMiddleware`，通过 `ainvoke` 或 `astream` 调用。中间件按单个工具调用处理恢复，无法撤回已并行发出的其他请求。前一步的结果决定能否执行下一步时，请使用[串行工具节点](README.md)。同一工具包含多个操作时，可传入按操作选择策略的函数。对写入结果的核实应以外部服务的可信记录为准。
