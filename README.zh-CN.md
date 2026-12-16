<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray · 曦光</h1>

<p align="center">
  <strong>让智能体在工具调用中断后核实结果、继续执行</strong><br>
  Python 3.12+ · 核心包仅依赖标准库 · <a href="LICENSE">MIT</a>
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

使用 Python 3.12 或更高版本创建虚拟环境。在仓库根目录，根据接入方式选择一条命令。

**Python 工具或智能体**只需安装核心包。

```sh
python -m pip install .
```

**LangChain 或 LangGraph** 需要同时安装适配器和同版核心包。

```sh
python -m pip install . ./integrations/langchain
```

使用发行包时，参见 [PyPI 与离线安装](docs/integration.zh-CN.md#安装)。升级前，请用原版本、原日志和原检查点[处理尚未结束的操作](docs/integration.zh-CN.md#快照格式与升级)。

## 先验证一次写入中断

从配套的源码仓库根目录或解压后的源码包根目录运行下方命令。示例只使用临时文件，不需要模型密钥，也不会访问 GitHub。单独安装的 wheel 不含该脚本。

```sh
python examples/07_lost_reply.py
```

看到 `Worker exits before reply` 表示评论已保存，进程按预期退出。父进程会自动重启工作进程。直接重发产生两条评论。手工回查和 Dawnray 都只保留原评论，各发送一次指向原编号的通知。Dawnray 显示 `Outcome unknown` 时，通知数应仍为零。

[查看三组外部记录](docs/experiment.md#评论已发出但回执丢失) · [仅安装了 wheel 时运行单操作示例](docs/execution.md#在现有应用中执行一项操作)

![进程重新启动，查到原评论后继续通知](docs/restart.gif)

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

同一操作只交给一个执行者。[图适配器](integrations/langchain/README.md#中文说明)默认按线程隔离回执。跨线程接手时，设置 `identity_mode="business"`，并提供可信作用域、稳定业务键和授权回调。权限设置、[持久化](docs/sqlite.md#单机持久化)和结果核实见[接入指南](docs/integration.zh-CN.md)。

如果写入回执丢失，可在操作到期前沿用原身份[恢复调用](docs/execution.md#恢复调用)。到期后若结果仍未确认，可[只读核实写入结果](docs/execution.md#核实过期写入)。核实不会重发请求，也不会恢复工作流。排查问题时可[查看工具历史](docs/sqlite.md#工具事件)。

[跨进程恢复 LangGraph 工作流](integrations/langchain/examples/README.md) · [更多接入案例](community/README.md#中文实验导读) · [路线图](docs/roadmap.md#参与试用) · [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [发布流程](RELEASING.md)
