# Recover a graph in a new process

Use Python 3.12 or later. The [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) contains the example script. From its extracted root, install the PyPI adapter and the optional checkpoint backend used by this example. The script runs locally without API credentials.

```sh
python -m pip install langchain-dawnray==0.1.0b2 "langgraph-checkpoint-sqlite>=3.2,<4"
python integrations/langchain/examples/disk_recovery.py
```

If you unpacked only the adapter source distribution, run `python examples/disk_recovery.py` from that package's root.

The first process commits a read and a comment to a simulated service. It exits immediately after the comment commits. The second process opens the graph checkpoint and Dawnray journal from disk. It reuses the read, looks up the original comment by its stable execution reference and sends the pending notification.

The service table has no uniqueness constraint. The script checks both processes' exit codes and counts the actual service writes. A duplicated comment, an early notification or an incorrect tool reply fails the demonstration.

## 进程中断实验

在 Python 3.12 或更高版本的虚拟环境中，进入[完整源码](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)的根目录，运行上面的两条命令。适配器会自动安装同版核心包，额外的检查点依赖供本实验使用。如果只解压了适配器的源码发行包，第二条命令改为 `python examples/disk_recovery.py`。

第一个工作进程在评论写入服务后直接退出，后续通知仍未发出。新进程重开图检查点和工具日志，复用原读取结果，按执行标识找回评论编号，最后仅发送一次通知。外部服务使用独立文件，没有自动去重约束。脚本按每个进程退出后的实际操作记录核对结果，结束后清理临时文件。
