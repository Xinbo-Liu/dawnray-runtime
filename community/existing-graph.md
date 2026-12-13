# Add recovery to one tools node in an existing graph

A review workflow reads CI results, posts a summary and notifies the reviewer. The notification depends on the comment. If posting times out, the application needs a way to keep that last step pending.

In an async graph using `MessagesState`, keep the model, routing and checkpointer. Replace the tools node for this sequence. The following fragment assumes the existing graph builder, registered tools and a trusted lookup function.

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

The first exception reaches the application. Once the original worker stops, resume the failed graph on the same thread with `await app.ainvoke(None, config, durability="sync")`. The node reuses saved replies and asks `lookup(request, identity)` about an uncertain write. If the answer remains unknown, the node interrupts. A subsequent `Command(resume=True)` triggers another check. Only the trusted lookup can supply the missing receipt.

## Run the two integrations

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the test suite. From its root, install the adapter in a fresh Python 3.12 environment and run the local examples.

```sh
python -m pip install langchain-dawnray==0.1.0b2
python -m unittest discover -s integrations/langchain/tests -v
```

Use the [serial node](../integrations/langchain/README.md) when order matters. The [LangChain middleware](../integrations/langchain/src/langchain_dawnray/middleware.py) protects individual calls. Other calls in the same model response may already be running when one fails.

## 保留原图，只替换需要顺序保护的工具节点

读取测试结果、发布评论、通知审查人有先后关系。可以保留原有的模型、路由和检查点，将这组操作交给串行节点。上方片段中的工具列表和异步回查函数由应用提供。

首次异常会传给宿主。确认原工作进程已经停止后，使用相同线程恢复。节点复用已有回执，未确认的写入由可信函数回查。证据不足时后续通知仍然等待。跨进程恢复要求图检查点和工具日志都持久化。

如果各项操作可以并行，使用 LangChain 中间件保护单项调用即可。已经发出的其他请求仍可能继续执行。
