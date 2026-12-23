# A new tool call ID can still mean the same action

A code review agent asks for test results on PR 42. The model later plans the same read under another tool call ID. Which ID should the application keep?

Keep both call IDs for matching requests to replies. Separately, let the application decide whether the second request belongs to the same business action. In this example the test results belong to a particular revision. A new commit should get a fresh lookup even if the PR number stays the same.

The [OpenAI Agents SDK example](../integrations/openai/demo.py) runs two local model responses through the SDK runner. Each response requests the same tool with a distinct call ID. The host binds both requests to `pr-42/tests/revision-1` in the same scope. The handler reads the CI result once.

Run the demo from the repository root in a fresh Python 3.12 environment. The default command uses no credentials.

```sh
python -m pip install . "openai-agents~=0.27.0" "pydantic>=2.12,<3"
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

上例让 OpenAI Agents SDK 依次处理两条由本地模型生成的回复。模型给了两个不同的调用编号，但两次请求查的都是同一版本的测试结果，因此实际只读了一次。换了提交版本就要换业务键，否则可能取回旧版本的结果。

这三个标识分别由谁使用，决定了它们什么时候应该变化。模型用调用编号把请求和回复配对。应用用业务键判断两次请求是否指向同一项操作。外部服务则可以用执行标识识别重复请求，或找回原始回执。CrewAI 示例中，应用恢复原业务键，服务按执行标识查到原评论，模型无需记住数据库编号。

即使两封定时邮件的正文完全相同，只要本来就计划分两次发送，就应分配两个业务键。仅按参数的哈希值去重，可能会跳过第二次发送。
