# The payment timed out. Is it safe to resume the graph?

A payment request times out after two seconds. The last checkpoint still contains a request to pay the invoice. Can the agent safely try again?

In [LangGraph issue 9185](https://github.com/langchain-ai/langgraph/issues/9185), a developer reproduced this situation on LangGraph 1.2.12 with a local model endpoint and a simulated payment provider. The provider recorded the first payment immediately and delayed its response for five seconds. Resuming the failed node produced a second payment. The graph showed one successful tool message. No real money changed hands.

The two records answer different questions. The graph can tell you which result it saved. The provider can tell you which requests took effect. A worker can lose the reply between those events. [LangGraph's retry guidance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) explains why replay can reach the same external write again.

Before dispatch, persist a key for the intended action. Check what the provider promises for that key, including how long it remembers requests. On recovery, look for the original receipt. If a lookup returns no match while the first request could still settle, leave the outcome unresolved. Hold dependent actions such as issuing a confirmation until the status is clear.

## Try the same failure with a comment

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the tests. Run the commands from its root in a fresh Python 3.12 environment.

```sh
python -m pip install langchain-dawnray==0.1.0b2
python -m unittest discover -s integrations/langchain/tests -p test_node.py -v
```

In the [graph test](../integrations/langchain/tests/test_node.py), the simulated service records a comment and raises a timeout. Even a supplied resume message cannot release the notification. The graph continues when the trusted callback confirms the comment ID.

## 支付超时后，能直接恢复工作流吗？

上游实验使用本地模拟服务。服务已经记账，客户端却在收到响应前超时。失败节点重新执行后，服务里有两笔记录，图中只有一条成功消息。实验没有发生真实扣款。

恢复前要先核对服务端回执。只有外部服务确实支持去重，且仍在有效期内，原幂等键才能发挥作用。若请求仍可能在稍后生效，暂时查不到记录就应继续等待。

上面的离线测试用 PR 评论复现同类问题。可以观察人工恢复信号与外部证据的区别。只有可信回查确认了评论编号，后续通知才会执行。
