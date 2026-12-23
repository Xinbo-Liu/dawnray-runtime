# Recover a graph in a new process

Run both recovery scenarios from the repository root in a fresh Python 3.12+ environment. The script uses a local service and SQLite checkpoints. It needs no API credentials.

```sh
python -m pip install . ./integrations/langchain "langgraph-checkpoint-sqlite>=3.2,<4"
python integrations/langchain/examples/disk_recovery.py
```

If you unpacked only the adapter source distribution, install the matching packages and the SQLite checkpoint dependency, then run `python examples/disk_recovery.py` from that package's root.

In each scenario the first worker reads a check, commits a comment to the service and exits with code 42 before returning the receipt. The next worker reopens the persisted graph and journal. The notification waits for confirmation but takes no comment ID as input.

- **Same thread.** Resume the saved plan. Reuse the read, find the comment by execution reference and send the pending notification.
- **[Business identity](../README.md#operation-identity).** Submit a fresh plan on another thread. The first lookup is inconclusive, so the graph pauses before notification. Once the comment is verified, the node sends the notification and returns all replies with the new plan's call IDs.

The simulated service has no uniqueness constraint. The script checks both exit codes (42 and 0), the replies and the order of service records. Each scenario ends with one read, one comment and one notification. The temporary databases are removed on exit.

## 进程中断实验

在 Python 3.12 或更高版本的虚拟环境里，从仓库根目录执行上面两条命令。脚本使用本地模拟服务和 SQLite 检查点，无需 API 密钥。若只解压了适配器源码发行包，请先安装配套软件包和 SQLite 检查点依赖，再从包根目录运行 `python examples/disk_recovery.py`。

两组实验都让第一个进程读取检查结果并发布评论。服务保存评论后，进程在返回回执前以退出码 42 结束。第二个进程重新打开图检查点和工具日志。确认评论已发布后即可发送通知，通知参数中不含评论编号。

- **继续原线程。** 新进程从检查点取出计划，复用已读到的检查结果，再按执行标识找回评论编号，最后发送通知。
- **换一个线程接手。** 新线程沿用原业务键和作用域，但提交自己的计划。第一次查询还无法确定评论是否发布，通知继续等待。核实后，节点发送通知，再按新计划里的调用编号一起返回所有回执。

模拟服务允许重复写入，因此可以直接从服务记录判断有没有重复执行。脚本会核对两个进程的退出码（42 和 0）、回执和服务记录的顺序。每组最后都只有一次读取、一条评论和一条通知。实验结束后自动清理临时数据库。
