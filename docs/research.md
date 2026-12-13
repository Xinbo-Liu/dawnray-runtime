# Recover a quarterly research report

Run the [offline example](../examples/08_research.py) in a fresh Python 3.12 environment from the root of the extracted [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip). No model or credentials are needed.

```sh
python -m pip install dawnray-runtime==0.1.0b2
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

在 Python 3.12 虚拟环境中，从[Beta 2 源码](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)解压后的项目根目录运行上方命令。两份虚构季报采用相同单位。收入从 120 增至 150，环比增长 25%。毛利率按收入减成本后除以收入计算，从 30% 增至 36%，提高 6 个百分点。

第二份资料首次读取超时。恢复时复用第一份资料，第二份沿用原执行标识重试。报告提交后回执丢失，执行器暂停再次写入。只有查到唯一匹配的执行标识并核对正文后，才能补录报告编号。脚本会检查实际读取顺序、计算结果和报告总数。

本例使用同一进程中的新执行器，计算可以重复。退出后会清理临时文件。资料版本固定，修订报告应使用新的业务标识。实际系统需要可靠的外部证据才能核实未知结果。
