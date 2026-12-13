# Recover a graph in a new process

From the repository root, install the two local packages and LangGraph's optional SQLite checkpointer. No API key or network call is needed at runtime.

```sh
python -m pip install . ./integrations/langchain "langgraph-checkpoint-sqlite>=3.2,<4"
python integrations/langchain/examples/disk_recovery.py
```

The first process commits a read and a comment to a simulated service. It exits immediately after the comment commits. The second process opens the graph checkpoint and Dawnray journal from disk. It reuses the read, looks up the original comment by its stable execution reference and sends the pending notification.

The service table has no uniqueness constraint. The script checks both processes' exit codes and counts the actual service writes. A duplicated comment, an early notification or an incorrect tool reply fails the demonstration.

## 进程中断实验

第一个工作进程在评论写入服务后直接退出，后续通知仍未发出。新进程重开图检查点和工具日志，复用原读取结果，按执行标识找回评论编号，最后仅发送一次通知。外部服务使用独立文件，没有自动去重约束。脚本按每个进程退出后的实际操作记录核对结果，结束后清理临时文件。
