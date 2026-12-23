<h1 align="center"><img src="docs/dawnray.svg" width="40" alt=""> Dawnray · 曦光</h1>

<p align="center">
  <strong>支持工具调用恢复的 Python 智能体运行时</strong><br>
  Python 3.12+ · 核心包仅依赖标准库 · <a href="LICENSE">MIT</a>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="#安装">安装</a> ·
  <a href="docs/integration.zh-CN.md">接入指南</a> ·
  <a href="CHANGELOG.md">版本记录</a>
</p>

Dawnray 是一个轻量级 Python 运行时，帮助智能体在进程重启后恢复中断的工具调用。它尤其适用于重复执行代价较高的外部写入。恢复时，Dawnray 复用已确认的结果。写入结果尚未确认时，依赖该结果的后续步骤将暂停。

应用可以保留现有调度方式，仅为选定的工具调用接入 Dawnray，也可以由 Dawnray 统一调度模型、工具和子任务。

## 恢复机制与适用范围

外部服务可能已经完成写入，而[工作流检查点](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency)尚未保存回执。为便于中断后核实结果，Dawnray 在调用工具前保存执行标识，应用负责将其传给外部服务。接入前应确认服务能否据此识别重复请求或查回原始回执。若两者均不支持，恢复前可能需要人工核实。

同一工具可以按操作分别配置[恢复策略](docs/integration.zh-CN.md#1-定义操作和恢复策略)。

- **结果未知时暂停**（`block_unknown`）是默认策略。只有确认此前的请求均未生效且今后也不会生效，才允许再次执行。
- **安全重试**（`safe_retry`）适用于重复执行不会产生额外影响的操作。原计划和当前策略均允许重试时，引擎还会检查当前权限、剩余时间和尝试次数。

## 安装

使用 Python 3.12 或更高版本创建虚拟环境，在源码根目录按需执行以下命令之一。

**仅安装核心包**

```sh
python -m pip install .
```

**安装核心包及适用于 LangChain 和 LangGraph 的适配器**

```sh
python -m pip install . ./integrations/langchain
```

`main` 分支可能包含尚未发布的改动。选择 [PyPI 或离线安装](docs/integration.zh-CN.md#从-pypi-安装)时，请查阅[对应版本](https://github.com/Xinbo-Liu/dawnray-runtime/releases)的指南。适配器与核心包的版本必须一致。

升级前，请沿用原版本、日志和检查点，[处理尚未完成的操作](docs/integration.zh-CN.md#快照格式与升级)。升级后，新版本只接收新操作。

## 选择接入方式

| 应用场景                              | 接口                                                           | 调度方式                                     |
|---------------------------------------|----------------------------------------------------------------|----------------------------------------------|
| 在现有 Python 应用中恢复单项操作      | [`ToolExecutor`](docs/execution.md#在现有应用中执行一项操作)   | 应用指定稳定的业务键，自行决定调用顺序       |
| 在 LangGraph 中按顺序执行工具调用     | [`DawnrayToolNode`](integrations/langchain/README.md#中文说明) | 沿用原图和检查点，依次执行参数已确定的调用   |
| 在 LangChain 中执行相互独立的工具调用 | [`RecoveryMiddleware`](integrations/langchain/middleware.md)   | 在 `create_agent` 中注册中间件，保留并行调度 |
| 运行完整的智能体任务                  | [`RuntimeEngine`](docs/integration.zh-CN.md)                   | 引擎协调模型调用、工具执行和子任务           |

跨进程恢复需要[持久化日志](docs/sqlite.md#单机持久化)。应用须确保每项操作在同一时间只有一个执行者。使用 LangGraph 时，还需持久化图检查点。

[图适配器](integrations/langchain/README.md#恢复与交接)默认按线程隔离回执。跨线程复用回执需设置 `identity_mode="business"`，并由应用提供可信的作用域、稳定的业务键和授权回调。

操作到期前，应用可以沿用原标识[恢复调用](docs/execution.md#恢复调用)。到期后，已保存的回执仍可经授权读取。对于结果尚未确认的写入，应用可通过[只读接口核实结果](docs/execution.md#核实过期写入)。查询不会重发请求或恢复工作流。

## 验证与参考资料

在源码根目录运行 `python examples/07_lost_reply.py`，可离线验证进程中断后的恢复行为。[对照实验](docs/experiment.md#评论已发出但回执丢失)提供运行说明和预期结果。

[恢复流程图](docs/recovery.zh-CN.svg) · [工具调用历史](docs/sqlite.md#工具事件) · [LangGraph 跨进程恢复](integrations/langchain/examples/README.md) · [接入案例](community/README.md#中文实验导读)

[路线图](docs/roadmap.md#参与试用) · [贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [发布流程](RELEASING.md)
