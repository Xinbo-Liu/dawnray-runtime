# Kill the worker after the comment lands

One notification went out in every run of this experiment. Counting notifications alone would have missed a duplicate comment.

In [the Python experiment](../examples/07_lost_reply.py), a worker inserts a pull request summary into a simulated service. As soon as the database transaction commits, the worker calls `os._exit(42)`. Control never returns to the code waiting for a comment ID.

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the script. Run the commands from its root in a fresh Python 3.12 environment. No API key is needed.

```sh
python -m pip install dawnray-runtime==0.1.0b2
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

在[Beta 2 源码](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)解压后的项目根目录执行上面的命令。首个进程提交评论后立即退出，父进程确认服务中有一条评论、零条通知，再启动接手进程。三个实验都使用允许重复写入的本地模拟服务。

直接重发留下两条评论，通知指向第二条。手工保存标识再回查，以及使用 Dawnray 日志再回查，都只留下一条评论。两种方法都要求标识唯一匹配且正文一致。

三个实验最终各发送一次通知。若只看通知数量，就会漏掉重复评论。实验只中断了发布评论的进程，生产中的通知也需要自己的恢复策略。
