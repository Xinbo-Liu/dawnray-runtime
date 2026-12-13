<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray · 曦光</h1>

<p align="center">
  <strong>让智能体在工具调用中断后核实结果、继续执行</strong><br>
  Python 3.12+ · 核心包仅依赖标准库 · <a href="LICENSE">MIT</a> · <a href="https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2">0.1.0b2</a> · Beta
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="#安装">安装</a> ·
  <a href="docs/integration.zh-CN.md">接入指南</a> ·
  <a href="CHANGELOG.md">版本记录</a>
</p>

Dawnray 为智能体保存每次工具调用的执行记录。任务恢复时，它会复用已确认的结果，按预先设定的规则重试读取，并在写入结果尚未确认时暂停依赖它的后续操作。

代码审查助手要在拉取请求里发布一条评论，再把链接发给审查人。服务端已保存评论，工作进程却在收到编号前退出。重启后，助手怎样才能找回这条评论并发送链接，避免再发一遍？

## 工作流和工具如何配合

[LangGraph 的检查点](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency)保存图的进度。外部服务可能在图保存结果之前就完成了写入。Dawnray 在调用工具之前保存操作标识，让应用在恢复后仍能用同一个标识查询服务。

当服务确认评论已经发布，Dawnray 会保存原来的评论编号，工作流可以继续通知。只有服务明确确认之前的请求均未生效、以后也不会再生效，才允许重新尝试一次。如果暂时无法判断，依赖这条评论的操作会继续等待。

![复用已确认的结果，等待外部服务确认写入后继续](docs/recovery.zh-CN.svg)

## 安装

在 Python 3.12 或更高版本的虚拟环境中，根据项目需要选择一条命令，从 PyPI 安装 **Beta 2**。

在 **Python 工具或智能体** 中使用 Dawnray，安装核心包 [dawnray-runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) 即可。

```sh
python -m pip install dawnray-runtime==0.1.0b2
```

使用 **LangChain 或 LangGraph** 时，直接安装 [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/)。pip 会自动安装同版核心包和两个框架。

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

[GitHub 发行文件与校验值](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2) · [离线安装与源码安装](docs/integration.zh-CN.md#安装)

## 选择接入方式

| 现有应用                           | 接入位置                                                                                          |
|------------------------------------|---------------------------------------------------------------------------------------------------|
| Python 工具函数                    | 用 [ToolExecutor](docs/execution.md#在现有应用中执行一项操作) 为操作指定稳定的业务标识            |
| LangGraph 中有先后依赖的工具       | 用 [DawnrayToolNode](integrations/langchain/README.md) 顺序执行同批调用，沿用原图和检查点         |
| LangChain 中相互独立的工具         | 在 `create_agent` 中加入 [RecoveryMiddleware](integrations/langchain/middleware.md)，保留并行调度 |
| 需要模型调用、工具执行和子任务调度 | 用 [RuntimeEngine](docs/integration.zh-CN.md) 管理完整的执行循环                                  |

在同一工具中，读取检查结果和发布评论可以分别配置恢复策略。

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

[接入指南](docs/integration.zh-CN.md)介绍如何设置权限、[保存进度](docs/sqlite.md#单机持久化)和核实结果。同一操作只交给一个工作进程执行。恢复任务时，请沿用保存快照时的 Dawnray 版本。

## 故障恢复实测

在[进程中断对照实验](docs/experiment.md#评论已发出但回执丢失)中，模拟服务保存评论后，进程立即退出。直接重发留下了两条评论。手工回查和 Dawnray 都只留下一条，并用原来的评论编号发送通知。

![进程重新启动，查到原评论后继续通知](docs/restart.gif)

[跨进程恢复 LangGraph 工作流](integrations/langchain/examples/README.md) · [更多接入案例](community/README.md#中文实验导读) · [路线图](docs/roadmap.md#参与试用) · [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [发布流程](RELEASING.md)
