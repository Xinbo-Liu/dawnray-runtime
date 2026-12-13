# Field notes on recovering tool calls

Each article includes a reproducible experiment and a Chinese summary. The examples use local data and run without paid API calls. Install the packages from [PyPI](../README.md#installation) as shown in each article. The scripts and tests are in the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip). Run the commands from its extracted root.

| Question                                                              | Experiment                                                 |
|-----------------------------------------------------------------------|------------------------------------------------------------|
| [What survives a worker exit?](worker-exit.md)                        | Count actual writes in a service that permits duplicates.  |
| [How can two attempts leave one comment?](retries-and-checkpoints.md) | Compare a retry policy, a saved result and a provider key. |
| [What if the model changes the call ID?](operation-identity.md)       | Reuse a business action across a new plan.                 |
| [Where does recovery fit in an existing graph?](existing-graph.md)    | Use a serial node or protect individual calls.             |

## Further integrations and use cases

Explore [MCP](../integrations/mcp/README.md), [OpenAI Agents SDK](../integrations/openai/README.md), [CrewAI](../integrations/crewai/README.md) or [local Qwen inference](../integrations/qwen/README.md). The [research report](../docs/research.md) and [payment timeout](payment-timeout.md) articles apply the same rules to domain-specific workflows.

## Share the experiment

Use the [restart replay](../docs/restart.gif) and [method](../docs/experiment.md) together so viewers can verify the result. A short description for a technical demo follows.

> A worker posts a comment, then exits before the caller sees the ID. The service accepts duplicates. On restart, blind replay leaves two comments. Manual lookup and Dawnray each find the original. The example shows the three runs and when it is safe to notify the reviewer.

For the [LangChain community](https://www.langchain.com/join-community), use the designated Slack channel for project announcements. Keep [forum discussions](https://forum.langchain.com/guidelines) focused on the technical question. For a Show HN or Reddit demo, share a runnable public checkout, disclose authorship and follow the community's posting rules. Link only public, released versions.

## 中文实验导读

各篇文章的命令会从 [PyPI](../README.zh-CN.md#安装) 安装所需的包。脚本和测试文件在 [Beta 2 源码压缩包](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)中，解压后请在项目根目录运行。

可以从[进程退出对照实验](worker-exit.md)开始，接着看[检查点与幂等键](retries-and-checkpoints.md)、[业务身份](operation-identity.md)和[原图接入](existing-graph.md)。另有 [MCP](../integrations/mcp/README.md)、[OpenAI Agents SDK](../integrations/openai/README.md)、[CrewAI](../integrations/crewai/README.md) 及[本地 Qwen](../integrations/qwen/README.md) 的接入示例。行业案例包括[研究报告](../docs/research.md)和[支付超时](payment-timeout.md)。

> 评论已经写入，工作进程却在收到编号前退出。重新启动后，直接重发会产生两条评论。手工回查与 Dawnray 都找到了原评论。三组实验使用允许重复写入的本地服务，实际记录了什么时候可以通知审查人。

录制演示时保留故障前后两组外部计数。第一个画面展示评论已经写入，第二个画面展示恢复时暂停通知，最后显示回查到的评论编号和通知次数。在掘金、知乎或 V2EX 写复现说明时附上公开版本和运行命令。视频可使用同一实验的回放与字幕，避免使用第三方业务数据。
