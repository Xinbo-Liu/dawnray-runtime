# Add recovery to one tools node in an existing graph

A review workflow must confirm that a comment was posted before it notifies the reviewer. If the notification text and recipient are already known, the graph can plan both calls together. A lost reply to the first call keeps the second one pending.

In an async graph using `MessagesState`, keep the model, routing and checkpointer. Replace the tools node for this sequence. The following fragment assumes the existing graph builder, registered tools and a trusted lookup function.

The node returns all replies together. If the notification must include a link from the new comment, read the receipt in a later graph step and plan the notification there.

```python
from langchain_dawnray import DawnrayToolNode

builder.add_node("tools", DawnrayToolNode(
    tools,
    journal="review.db",
    scope="reviews/team-a",
    recovery={"read_check": "safe_retry"},
    reconcile=lookup,
))
```

Use `await app.ainvoke(plan, config, durability="sync")` with the compiled graph so the model's plan is durable before the first tool runs. Keep a stable thread ID. For a process restart, both the graph checkpointer and the SQLite journal must survive.

After a tool error, wait for the original worker and any pending save to finish. Within the operation deadline, resume the failed graph on the same thread with `await app.ainvoke(None, config, durability="sync")`. After expiry, [inspect the write](../integrations/langchain/README.md#inspect-an-expired-write) without running the graph. The node reuses saved replies and asks `lookup(request, identity)` about an uncertain write. If the answer remains unknown, the node interrupts. A subsequent `Command(resume=True)` triggers another check. Only the trusted lookup can supply the missing receipt.

## Run the two integrations

From the repository root, install the runtime and adapter in a fresh Python 3.12+ environment. Run the node and middleware tests together.

```sh
python -m pip install . ./integrations/langchain
python -m unittest discover -s integrations/langchain/tests -v
```

Use the [serial node](../integrations/langchain/README.md) when order matters. The [LangChain middleware](../integrations/langchain/middleware.md) protects individual calls. Other calls in the same model response may already be running when one fails.

## 在原图中按顺序执行工具调用

审查流程要求先确认评论已经发布，再通知审查人。如果收件人和通知内容都已确定，可以把两项调用放进同一份计划。应用保留原有的模型、路由和检查点，只需替换工具节点。上方代码中的工具列表和异步查询函数由应用提供。

节点执行完这一批调用后才会一起返回回执。如果通知正文需要引用新评论的链接，请在后续图步骤中读取评论回执，再安排发送通知。

跨进程恢复要同时保存图检查点和工具日志。前者记录接下来要做的事，后者记录哪些事已有结果。工具报错后，先等原进程停止、日志写入结束。若仍在原期限内，就回到原线程恢复。节点会复用已有回执，并通过可信的查询函数核实评论。结果仍不确定时，通知继续等待。过期后可以直接[只读核实](../integrations/langchain/README.md#核实过期写入)。

如果各项操作互不依赖，可以用 LangChain 中间件分别恢复。某一项暂停时，其他已经发出的请求仍可能继续执行。
