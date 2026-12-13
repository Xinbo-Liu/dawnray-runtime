# A lost reply after a PR comment

[Source](../examples/07_lost_reply.py) · [30-second replay](restart.gif) · [简体中文](#评论已发出但回执丢失)

Does a restarted worker post a second comment? Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the experiment. From its root, run the commands below in a Python 3.12+ virtual environment. Only the local simulation receives comments and notifications.

```sh
python -m pip install dawnray-runtime==0.1.0b2
python examples/07_lost_reply.py
```

Each case runs against a fresh SQLite file that accepts duplicate writes. The first worker commits a comment and calls `os._exit(42)` before sending the result back to the caller. The parent checks the service for one comment and zero notifications, then starts a new worker. The service and the runtime journal use separate files.

| Recovery      | Comments | Notifications | Comment referenced |
|---------------|---------:|--------------:|--------------------|
| Blind retry   |        2 |             1 | #2                 |
| Manual lookup |        1 |             1 | #1                 |
| Dawnray       |        1 |             1 | #1                 |

The manual control saves a stable key before dispatch and looks it up on restart, following [LangGraph's guidance on external writes](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency). Dawnray records the execution identity and raises `ToolOutcomeUnknown` on restart. The caller checks that no notification was sent, then supplies a read-only `reconcile` callback. Both protected cases require a unique matching comment. A missing or ambiguous result leaves the notification unsent.

These are observed counts for one crash point in a local Python simulation. The experiment measures neither framework performance nor a live GitHub deployment. A service without reliable lookup or deduplication may need human review. The example only injects a failure into the comment operation. A real notification service needs its own recovery policy.

## 评论已发出但回执丢失

使用 Python 3.12 或更高版本，在虚拟环境下从[Beta 2 源码](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)解压后的项目根目录运行上方两条命令。实验使用本地模拟服务，无需模型密钥，也不会访问 GitHub。

每组使用新的 SQLite 文件，服务允许重复写入，运行时日志与服务数据分开存储。首个进程在提交评论后、返回结果前调用 `os._exit(42)`。父进程先确认有一条评论且没有通知，再启动接手进程。

| 恢复方式 | 评论数 | 通知数 | 通知引用的评论 |
|----------|-------:|-------:|----------------|
| 直接重发 |      2 |      1 | #2             |
| 手工核实 |      1 |      1 | #1             |
| Dawnray  |      1 |      1 | #1             |

手工方案在发送前保存稳定的业务标识，重新启动时按标识回查。Dawnray 保存执行标识，重启后先抛出 `ToolOutcomeUnknown`。调用方确认通知数仍为零，再通过 `reconcile` 回查。两种方案均要求仅有一条匹配记录且正文相符。没有匹配记录或结果存在歧义时，后续通知仍需等待。

以上结果只覆盖模拟服务中评论写入后的中断，无法推断其他框架的性能或真实 GitHub 服务的行为。外部服务缺少可靠查询和去重能力时，可能需要人工核实。实际应用中的通知操作也应单独配置恢复策略。
