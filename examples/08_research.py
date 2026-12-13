"""用两份虚构季报生成研究摘要，分别恢复读取超时和保存回执丢失。"""

import asyncio
import json
import sqlite3
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from dawnray_runtime.execution import ToolExecutor, ToolOutcomeUnknown

STATEMENTS = {
    "Q1": {"revenue": 120, "cost": 84},
    "Q2": {"revenue": 150, "cost": 96},
}


def summarize(first: dict[str, int], second: dict[str, int]) -> str:
    """按同一计量单位计算季度收入增速和毛利率变化，报告保留两期资料标识。"""
    def margin(row: dict[str, int]) -> float:
        """取当季收入为分母。"""
        return (row["revenue"] - row["cost"]) / row["revenue"]

    growth = (second["revenue"] - first["revenue"]) / first["revenue"]
    change = (margin(second) - margin(first)) * 100
    return (f"Q1 to Q2 revenue {first['revenue']} -> {second['revenue']} ({growth:+.1%}). "
            f"Gross margin {margin(first):.1%} -> {margin(second):.1%} ({change:+.1f} pp).")


async def research(folder: Path, reports: sqlite3.Connection) -> None:
    """每次恢复重新打开日志。报告存储允许重复写入，独立记录实际保存次数。"""
    reports.execute("CREATE TABLE reports(id INTEGER PRIMARY KEY, ref TEXT, body TEXT)")
    reads: list[tuple[str, str]] = []

    async def fetch(quarter: str, ref: str) -> str:
        """第二份资料首次读取超时，恢复时允许重读同一版本。"""
        reads.append((quarter, ref))
        if quarter == "Q2" and len(reads) == 2:
            raise TimeoutError("Q2 read timed out")
        return json.dumps(STATEMENTS[quarter])

    async def run(verify: bool = False) -> str:
        """宿主以资料版本和报告版本确定操作身份，纯计算可重复执行。"""
        execute = partial(ToolExecutor(folder / "calls.db").execute, scope="sample/company-a/revision-1")
        rows = []
        for quarter in STATEMENTS:
            data = await execute(key=quarter, tool="fetch", arguments={"quarter": quarter},
                                 invoke=partial(fetch, quarter), recovery="safe_retry")
            rows.append(json.loads(data))
        body = summarize(*rows)

        async def publish(ref: str) -> str:
            """提交成功后丢失回执，调用方不能确定报告是否已保存。"""
            with reports:
                reports.execute("INSERT INTO reports(ref, body) VALUES (?, ?)", (ref, body))
            raise ConnectionError("Report committed, reply lost")

        async def lookup(ref: str) -> str | None:
            """仅在执行标识唯一匹配、正文与本期计算一致时确认原编号。"""
            matches = reports.execute("SELECT id, body FROM reports WHERE ref=?", (ref,)).fetchall()
            return str(matches[0][0]) if len(matches) == 1 and matches[0][1] == body else None

        return await execute(key="summary", tool="publish", arguments={"body": body},
                             invoke=publish, reconcile=lookup if verify else None)

    for expected in (TimeoutError, ConnectionError, ToolOutcomeUnknown):
        try:
            await run()
        except expected as error:
            print(error)
        else:
            raise RuntimeError(f"Expected {expected.__name__}")

    receipt = await run(verify=True)
    replay = await run()
    if [period for period, _ in reads] != ["Q1", "Q2", "Q2"] or reads[1][1] != reads[2][1]:
        raise RuntimeError("Expected only Q2 to retry with its original reference")
    expected_body = "Q1 to Q2 revenue 120 -> 150 (+25.0%). Gross margin 30.0% -> 36.0% (+6.0 pp)."
    saved = reports.execute("SELECT id, body FROM reports").fetchall()
    if receipt != replay or saved != [(int(receipt), expected_body)]:
        raise RuntimeError("Expected one verified report and the original receipt")
    print(f"Reads={len(reads)}, reports={len(saved)}. Report #{receipt}. {saved[0][1]}")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "reports.db")) as db:
        asyncio.run(research(Path(tmp), db))
