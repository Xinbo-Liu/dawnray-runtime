# A lost reply after a PR comment

[Source](../examples/07_lost_reply.py) · [30-second replay](restart.gif) · [简体中文](#评论已发出但回执丢失)

Does a restarted worker post a second comment? Run the experiment from the root of a matching checkout or extracted source distribution in a Python 3.12+ virtual environment. The wheel alone omits the script. The experiment uses temporary local files and requires neither model credentials nor access to GitHub.

```sh
python -m pip install .
python examples/07_lost_reply.py
```

`Worker exits before reply` marks the expected interruption. Each case runs against a fresh SQLite file that accepts duplicate writes. The first worker commits a comment and calls `os._exit(42)` before sending the result back to the caller. The parent checks the service for one comment and zero notifications, then starts a new worker. The service and the runtime journal use separate files. When Dawnray reports `Outcome unknown`, the notification count should still be zero.

| Recovery      | Comments | Notifications | Comment referenced |
|---------------|---------:|--------------:|--------------------|
| Blind retry   |        2 |             1 | #2                 |
| Manual lookup |        1 |             1 | #1                 |
| Dawnray       |        1 |             1 | #1                 |

The manual control saves a stable key before dispatch and looks it up on restart, following [LangGraph's guidance on external writes](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency). Dawnray records the execution identity and raises `ToolOutcomeUnknown` on restart. The caller checks that no notification was sent, then supplies a read-only `reconcile` callback. Both protected cases require a unique matching comment. A missing or ambiguous result leaves the notification unsent.

These are observed counts for one crash point in a local Python simulation. The experiment measures neither framework performance nor a live GitHub deployment. A service without reliable lookup or deduplication may need human review. The example only injects a failure into the comment operation. A real notification service needs its own recovery policy.

## Check each dependent write

The [workflow tests](../tests/test_workflow_recovery.py) also interrupt ticket creation, commenting, notification, task submission and result delivery separately. Run `python -m unittest discover -s tests -p test_workflow_recovery.py` from the source tree. They compare manual recovery with Dawnray using the same provider. Each step has its own identity. A submitted task can still be running when its ID is recovered.

## 评论已发出但回执丢失

在 Python 3.12 或更高版本的虚拟环境中，从仓库根目录或解压后的源码包根目录运行上面两条命令。单独安装的 wheel 不含实验脚本。实验只读写本地临时文件，无需模型密钥，也不会访问 GitHub。

看到 `Worker exits before reply` 时，首个工作进程已提交评论，随即调用 `os._exit(42)` 退出，没能把评论编号返回给调用方。父进程先确认服务里有一条评论、零条通知，再自动启动新进程。三组实验各用一份新建的 SQLite 数据库。模拟服务允许重复写入，服务数据和运行时日志分别保存在不同的文件里。

| 恢复方式 | 评论数 | 通知数 | 通知引用的评论 |
|----------|-------:|-------:|----------------|
| 直接重发 |      2 |      1 | #2             |
| 手工核实 |      1 |      1 | #1             |
| Dawnray  |      1 |      1 | #1             |

三组最终都发出了一条通知。区别在于，直接重发新增了第二条评论，通知也指向了新编号。手工恢复时，应用在发送请求前保存业务标识，重启后用它查找原评论。使用 Dawnray 时，运行时会保存执行标识。重启后首次尝试恢复会触发 `ToolOutcomeUnknown`。此时输出 `Outcome unknown`，通知数应当仍为零。

随后，应用通过 `reconcile` 查询评论服务。手工恢复和 Dawnray 都要求只有一条评论与标识匹配，而且正文一致。查不到评论或存在多条候选记录时，两种方式都会暂缓通知。可对照[进程重启演示](restart.gif)查看执行顺序。

这些数字只反映本地模拟服务在评论写入后发生中断的情况，不能用来推断框架性能或 GitHub 的实际行为。若外部服务无法可靠地查询原请求或去重，可能需要人工核实。通知本身也可能在发送后丢失回执，因此在实际应用中应为它单独配置恢复策略。

### 验证每一步写入

从源码根目录运行 `python -m unittest discover -s tests -p test_workflow_recovery.py`。[工作流测试](../tests/test_workflow_recovery.py)会依次模拟在创建工单、发布评论、发送通知、提交任务和交付结果后退出进程。手工恢复和 Dawnray 都使用同一个服务，为每一步分配独立的标识。尤其要注意，找回受理编号时，服务可能还在处理任务。只有原任务完成后，才能交付结果。
