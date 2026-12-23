# Kill the worker after the comment lands

One notification went out in every run of this experiment. Counting notifications alone would have missed a duplicate comment.

In [the Python experiment](../examples/07_lost_reply.py), a worker inserts a pull request summary into a simulated service. As soon as the database transaction commits, the worker calls `os._exit(42)`. Control never returns to the code waiting for a comment ID.

Run the script from the repository root in a fresh Python 3.12+ environment. No API key is needed.

```sh
python -m pip install .
python examples/07_lost_reply.py
```

The parent process checks for one saved comment and zero notifications before it starts the second worker. Each method gets a fresh service database. All three services accept duplicate writes.

| Recovery method                                 | Comments after restart | Notification refers to |
|-------------------------------------------------|-----------------------:|------------------------|
| Repeat the request                              |                      2 | Comment #2             |
| Save a key and look up the comment manually     |                      1 | Comment #1             |
| Recover through Dawnray and look up the comment |                      1 | Comment #1             |

The manual version saves its intent in a text file. Dawnray stores an execution reference in a separate journal. Both use the same lookup. It accepts exactly one row whose reference and body match the expected comment. Either a missing row or an ambiguous match leaves the caller without a receipt.

Why check the body as well? If a stale key points to last week’s summary, finding one matching ID could still send the reviewer to the wrong comment.

The experiment covers a specific crash point. The notification itself would need independent protection if its delivery could also lose a reply.

## 评论提交后，直接终止进程

从仓库根目录执行上面的命令。第一个工作进程刚提交评论就退出。父进程确认服务中已有一条评论、尚未发送通知，才启动新进程。三组实验使用的本地模拟服务都允许重复写入。

直接重发时，服务里会留下两条评论，通知指向第二条。手工恢复和 Dawnray 都会先用保存的标识查找原评论。只有一条记录与标识匹配、正文也一致时，才会使用原编号发送通知。

三组实验最后都只发了一次通知。因此，判断有没有重复写入，还要核对评论总数和通知中的编号。实验只在发布评论时中断进程。实际应用还应为发送通知这一步单独配置恢复策略。
