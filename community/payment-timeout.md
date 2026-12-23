# The payment timed out. Is it safe to resume the graph?

A payment request times out after two seconds. The last checkpoint still contains a request to pay the invoice. Can the agent safely try again?

In [LangGraph issue 9185](https://github.com/langchain-ai/langgraph/issues/9185), a developer reproduced this situation on LangGraph 1.2.12 with a local model endpoint and a simulated payment provider. The provider recorded the first payment immediately and delayed its response for five seconds. Resuming the failed node produced a second payment. The graph showed one successful tool message. No real money changed hands.

The two records answer different questions. The graph can tell you which result it saved. The provider can tell you which requests took effect. A worker can lose the reply between those events. [LangGraph's retry guidance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) explains why replay can reach the same external write again.

Before dispatch, persist a key for the intended action. Check what the provider promises for that key, including how long it remembers requests. On recovery, look for the original receipt. If a lookup returns no match while the first request could still settle, leave the outcome unresolved. Hold dependent actions such as issuing a confirmation until the status is clear.

## Try the same failure with a comment

Run the graph tests from the repository root in a fresh Python 3.12+ environment. The local service simulates an uncertain write.

```sh
python -m pip install . ./integrations/langchain
python -m unittest discover -s integrations/langchain/tests -p test_node.py -v
```

In the [graph test](../integrations/langchain/tests/test_node.py), the simulated service records a comment and raises a timeout. Even a supplied resume message cannot release the notification. The graph continues when the trusted callback confirms the comment ID.

## 支付超时后，能直接恢复工作流吗？

上游实验中，本地模拟服务已经记账，客户端却在收到响应前超时。图重新执行失败的节点后，只显示一条成功消息，服务端却留下了两笔记录。实验没有发生真实扣款。

因此，恢复前要先向服务核对原请求。只有服务确实按幂等键去重，而且原键仍在有效期内，重复提交才有相应保障。若请求可能稍后才生效，即使眼下没有查到记录，也应继续等待。

上面的离线测试用 PR 评论复现了同样的问题。人工发出恢复信号后，程序会再查一次服务。只有可信的查询结果确认了原评论编号，程序才会发送通知。
