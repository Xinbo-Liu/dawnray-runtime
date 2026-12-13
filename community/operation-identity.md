# A new tool call ID can still mean the same action

A code review agent asks for test results on PR 42. The model later plans the same read under another tool call ID. Which ID should the application keep?

Keep both call IDs for matching requests to replies. Separately, let the application decide whether the second request belongs to the same business action. In this example the test results belong to a particular revision. A new commit should get a fresh lookup even if the PR number stays the same.

The [OpenAI Agents SDK example](../integrations/openai/demo.py) runs two local model responses through the SDK runner. Each response requests the same tool with a distinct call ID. The host binds both requests to `pr-42/tests/revision-1` in the same scope. The handler reads the CI result once.

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the demo. Run the commands from its root in a fresh Python 3.12 environment. The default command uses no credentials.

```sh
python -m pip install dawnray-runtime==0.1.0b2 "openai-agents~=0.27.0" "pydantic>=2.12,<3"
python integrations/openai/demo.py
```

Keep three identities separate when applying this pattern to writes.

| Identity               | Owner              | Purpose                                                     |
|------------------------|--------------------|-------------------------------------------------------------|
| Business key and scope | Application        | Identify one intended action within a tenant and service    |
| Tool call ID           | Model or framework | Pair each tool request and reply                            |
| Execution reference    | Dawnray            | Carry the same identity to the service on a retry or lookup |

The [CrewAI example](../integrations/crewai/demo.py) illustrates the other half of the contract. After losing a reply, the host recreates the tool with the same key. The service uses the execution reference to identify the original comment. Neither side needs the model to remember a database ID.

Two identical email payloads might represent two scheduled sends. A hash of those payloads would collapse them. Give each scheduled send a separate business key. Reusing a key for changed arguments causes an identity conflict. Always recheck access before returning an earlier receipt.

## 模型换了调用编号，业务动作变了吗？

上述示例通过真实的 OpenAI Agents SDK 调度两次本地模型回复。两次调用编号不同，都查询同一版本的测试结果，最终只读取一次。新提交需要新的业务键，否则可能复用旧版本结果。

模型调用编号负责配对请求和回复，宿主提供的业务键标识本次意图，执行标识则用于向外部服务去重或回查。CrewAI 示例中，宿主恢复相同的业务键，外部服务按执行标识找回原评论，两者都无需依赖模型记住数据库编号。

两封正文相同、发送时间不同的定时邮件是两次业务动作。只按参数哈希去重，就可能误删第二次发送。
