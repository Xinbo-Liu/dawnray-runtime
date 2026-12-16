# Recover a graph in a new process

Run both recovery scenarios from the repository root in a fresh Python 3.12+ environment. The script uses a local service and SQLite checkpoints. It needs no API credentials.

```sh
python -m pip install . ./integrations/langchain "langgraph-checkpoint-sqlite>=3.2,<4"
python integrations/langchain/examples/disk_recovery.py
```

If you unpacked only the adapter source distribution, install the matching packages and the SQLite checkpoint dependency, then run `python examples/disk_recovery.py` from that package's root.

In each scenario the first worker reads a check, commits a comment to the service and exits with code 42 before returning the receipt. The next worker reopens the persisted graph and journal.

- **Same thread.** Resume the saved plan. Reuse the read, find the comment by execution reference and send the pending notification.
- **[Business identity](../README.md#operation-identity).** Submit a fresh plan on another thread. The first lookup is inconclusive, so the graph pauses before notification. After verification, the new thread gets the original receipt with its current tool call ID and sends the notification.

The simulated service has no uniqueness constraint. The script checks both exit codes (42 and 0), the replies and the order of service records. Each scenario ends with one read, one comment and one notification. The temporary databases are removed on exit.

## 进程中断实验

在 Python 3.12 或更高版本的虚拟环境里，从仓库根目录执行上面两条命令。脚本使用本地模拟服务和 SQLite 检查点，无需 API 密钥。若只解压了适配器源码发行包，请先安装配套软件包和 SQLite 检查点依赖，再从包根目录运行 `python examples/disk_recovery.py`。

两组实验都让首个进程读取检查结果、提交评论，在返回回执前以 42 退出。接手进程重新打开持久化的图和工具日志。

- **原线程恢复。** 沿用已保存的计划，复用读取结果，按执行标识找回评论编号，再发送通知。
- **跨线程交接。** 新线程用相同的业务身份提交新计划。首次回查证据不足，通知暂停。核实后，原回执绑定到新调用编号，随后发送通知。

模拟服务没有去重约束。脚本逐项检查两个进程的退出码（42 和 0）、回执以及服务记录顺序。每组实验各有一次读取、一条评论和一条通知，结束时清理临时数据库。
