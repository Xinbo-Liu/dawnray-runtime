# Field notes on recovering tool calls

Each article includes a reproducible experiment and a Chinese summary. The examples use local data and run without paid API calls. Run each article's commands from the repository root in a fresh virtual environment. For a published version, use the scripts and tests from its [source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases). See [installation](../README.md#installation) for package choices.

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

请先参照[安装说明](../README.zh-CN.md#安装)创建独立的虚拟环境，再从仓库根目录运行各篇文章中的命令。使用发行包时，请从同一[发布页](https://github.com/Xinbo-Liu/dawnray-runtime/releases)下载完整的源码压缩包，解压后从项目根目录运行配套脚本和测试。

建议从[进程退出实验](worker-exit.md)开始。观察三种恢复方式在服务中留下的记录，再看[检查点和幂等键各自解决什么问题](retries-and-checkpoints.md)。如果模型重试时换了调用编号，可以继续了解[如何识别同一项业务操作](operation-identity.md)，以及[怎样在现有图中接入恢复机制](existing-graph.md)。

按框架查找示例，可参阅 [MCP](../integrations/mcp/README.md)、[OpenAI Agents SDK](../integrations/openai/README.md)、[CrewAI](../integrations/crewai/README.md) 和[本地 Qwen](../integrations/qwen/README.md)。[季度研究报告](../docs/research.md)与[支付超时](payment-timeout.md)展示了同样的判断方法在其他业务中的用法。

> 评论已写入，工作进程却在收到编号前退出。重启后直接重发，会多出一条评论。手工查询和 Dawnray 都找回了原评论。三组实验使用同一个允许重复写入的本地服务，可以从服务记录中看出每组何时发出了通知。

录制演示时，请保留故障前后服务端的计数。先展示评论已经写入，再展示恢复期间通知仍在等待，最后显示查到的评论编号和通知次数。在掘金、知乎或 V2EX 介绍实验时，请附上公开版本号和运行命令。视频可以使用同一实验的回放和字幕，避免使用第三方业务数据。
