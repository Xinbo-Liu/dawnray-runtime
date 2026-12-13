# How two tool attempts can leave one comment

A review bot reports two attempts to post a test summary. The pull request has one comment. Three separate mechanisms explain those numbers.

**A retry** makes another attempt. A delay between attempts may help a busy service recover. Waiting longer cannot tell the caller whether the first attempt committed.

**A checkpoint** records progress. In [LangGraph's Functional API](https://docs.langchain.com/oss/python/langgraph/functional-api#idempotency), a completed task can supply its saved result during replay. An unfinished task can run again. Its external request may already have reached the service.

**Idempotency** means repeating the same action has the same effect. A comment service can enforce a unique execution reference. If it sees that reference again, it can return the original comment ID. The client must reuse the key and the service must enforce it.

## Check the two policies

Run this [local simulation](../examples/06_idempotent_retry.py) in a fresh Python 3.12 environment from the root of the extracted [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip).

```sh
python -m pip install dawnray-runtime==0.1.0b2
python examples/06_idempotent_retry.py
```

| Recovery policy | Tool attempts | Comments | Task state |
|-----------------|--------------:|---------:|------------|
| `block_unknown` |             1 |        1 | Blocked    |
| `safe_retry`    |             2 |        1 | Completed  |

The simulation drops the first reply. An SQLite uniqueness constraint prevents a duplicate, and the handler looks up the existing ID. With a service that inserts a new row on every request, the same retry policy could create a second comment.

The [MCP client example](../integrations/mcp/demo.py) sends a reference in request metadata. A server may ignore that metadata. Verify how the server handles repeated references before opting into retries.

This example restores a serialized snapshot in one process. The [worker exit experiment](../examples/07_lost_reply.py) also replaces the process and removes the uniqueness constraint.

## 两次调用为什么只有一条评论？

重试决定是否再发一次请求。检查点保存已经取得的进度。幂等性决定同一动作重复执行时会不会产生额外结果。

上面的示例中，第一次写入已提交，但回复丢失。默认策略让任务停下来核实。允许重试时，工具再次携带原执行标识，模拟服务依靠唯一约束保留一条评论，并返回原编号。若服务每次都新增一条记录，打开重试就可能造成重复。

MCP 客户端可以把执行标识放进请求元数据。服务端可能忽略该字段，启用重试前需要确认实际的去重行为。

这里的快照在同一进程内恢复。要观察真正的进程重启，可以继续运行第七个示例。
