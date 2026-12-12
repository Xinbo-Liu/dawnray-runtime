<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray · 曦光</h1>

<p align="center">
  <strong>支持任务恢复的 Python 智能体运行时</strong><br>
  Python 3.12+ · 仅依赖标准库 · <a href="LICENSE">MIT</a> · Beta
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="docs/integration.zh-CN.md">接入指南</a> ·
  <a href="CHANGELOG.md">版本记录</a>
</p>

Dawnray 让智能体在服务重启后继续处理未完成的任务。模型决定要用哪些工具，Dawnray 按顺序调用它们，逐一保存结果，再把结果交回模型。

## 任务从哪一步继续？

模型可以在一轮对话中请求多项操作。Dawnray 会先保存这一轮的所有请求，再按顺序调用工具。每次调用前，Dawnray 记录这一步已经开始，工具返回后再保存结果。

如果服务在两次调用之间中断，应用加载上次保存的进度后，Dawnray 就能沿用已有的结果，从下一步继续。

![Dawnray 直接使用已有结果。遇到结果未知的调用，默认停在这一步，后续操作暂不执行。](docs/recovery.zh-CN.svg)

如果服务在调用工具时中断，**工具可能已经执行成功，应用却还没保存结果。**

智能体在审查 Pull Request 时，可以放心地再读一次 CI 检查结果。如果它刚刚发了一条评论，却没收到确认，重试就可能发出两条相同的评论。

Dawnray 默认将任务标为阻塞，方便应用核对这次调用的结果。对于读取检查结果这类可以安全重复的操作，你可以允许恢复时自动重试。重试成功后，Dawnray 会继续执行下一步。

## 何时选择 Dawnray

在 [LangChain](https://docs.langchain.com/oss/python/langchain/agents) 中，你可以通过[工具中间件](https://docs.langchain.com/oss/python/langchain/middleware/custom)记录调用，决定何时重试。[LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence) 支持从检查点恢复工作流，也可以为[不同节点设置重试策略](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency)。

如果多个智能体共用一组工具，Dawnray 让你在**定义工具时就为每种操作设定恢复规则**。模型可以自由组合工具，所有使用这些工具的智能体都会遵循同一套规则。

## 接入应用

从 GitHub Releases 下载 wheel 文件，把 `PATH_TO_WHEEL` 换成文件路径，执行 `python -m pip install PATH_TO_WHEEL`。也可以在源码根目录执行 `python -m pip install .`。

用 `ToolOperation` 分别设置读取检查结果和发布摘要评论的恢复策略。

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

[接入指南](docs/integration.zh-CN.md)介绍如何连接模型与工具、设置权限和保存进度。恢复任务时，请使用保存快照时的 Dawnray 版本，加载最近一次提交的快照。

[参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [发布流程](RELEASING.md)
