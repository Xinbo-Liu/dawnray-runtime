# How two tool attempts can leave one comment

A review bot reports two attempts to post a test summary. The pull request has one comment. Three separate mechanisms explain those numbers.

**A retry** makes another attempt. A delay between attempts may help a busy service recover. Waiting longer cannot tell the caller whether the first attempt committed.

**A checkpoint** records progress. In [LangGraph's Functional API](https://docs.langchain.com/oss/python/langgraph/functional-api#idempotency), a completed task can supply its saved result during replay. An unfinished task can run again. Its external request may already have reached the service.

**Idempotency** means repeating the same action has the same effect. A comment service can enforce a unique execution reference. If it sees that reference again, it can return the original comment ID. The client must reuse the key and the service must enforce it.

## Check the two policies

Run this [local simulation](../examples/06_idempotent_retry.py) from the repository root in a fresh Python 3.12+ environment.

```sh
python -m pip install .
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

检查点记录工作流执行到了哪一步，重试策略决定是否再次发送请求。至于服务收到第二次请求后会不会再写一条评论，取决于服务能否识别并合并重复请求。

上例中，服务已经保存了第一条评论，回复却丢失了。默认策略会让任务停下来核实。允许重试时，工具会把原执行标识再发一次。模拟服务对这个标识设有唯一约束，因此只保留一条评论，并返回原编号。换成每次都新增记录的服务，同样的重试就可能发出两条评论。

MCP 客户端可以把执行标识放进请求的元数据。服务端可能忽略这个字段，所以要先确认服务实际如何去重，再决定是否启用重试。

这里是在同一进程内从快照恢复。要观察工作进程真正退出后如何恢复，请运行[第七个示例](../docs/experiment.md#评论已发出但回执丢失)。
