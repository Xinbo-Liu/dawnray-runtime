# Recover a quarterly research report

Run the [offline example](../examples/08_research.py) from the repository root in a fresh Python 3.12+ environment. No model or credentials are needed.

```sh
python -m pip install .
python examples/08_research.py
```

Two fictional statements use the same units. Gross margin is revenue minus cost, divided by revenue.

| Period | Revenue | Cost | Gross margin |
|--------|--------:|-----:|-------------:|
| Q1     |     120 |   84 |          30% |
| Q2     |     150 |   96 |          36% |

Revenue grew by 25%. Gross margin increased by 6 percentage points.

The first Q2 retrieval times out. On re-entry, the executor reuses Q1 and retries Q2 with the original execution reference. The report store then commits the summary but loses the reply. It accepts duplicates, so Dawnray blocks the uncertain write. A read-only lookup must find exactly one report with the expected reference and body. After verification, another run returns the same report ID. The script checks the three actual reads, the calculation and the single stored report.

This example reopens the SQLite journal within one process. The input version stays fixed, the calculation can repeat, and the temporary files disappear on exit. Use a new business identity for a revised report. A production store must provide reliable evidence before a missing receipt can be resolved.

## 恢复季度研究报告

在 Python 3.12 或更高版本的虚拟环境中，从仓库根目录运行上方命令。两份虚构季报采用相同的计量单位。收入从 120 增至 150，环比增长 25%。用收入减去成本，再除以收入，可得毛利率从 30% 升至 36%，提高了 6 个百分点。

这个例子把两种中断放在同一份报告里。第一次读取第二份资料时超时，恢复后只需沿用原执行标识重读第二份，第一份的结果仍然可用。提交报告后又丢失了回执，这时直接重发可能多出一份报告。执行器会先暂停写入，等应用按执行标识找到唯一一份报告并核对正文，再保存原报告编号。

脚本在同一进程内创建新的执行器，检查实际读取顺序、计算结果和报告总数，退出时清理临时文件。资料版本固定，计算可以重复。修订报告属于新的操作，要另分配业务键。实际接入时，仍需以外部服务的可靠记录核实写入结果。
