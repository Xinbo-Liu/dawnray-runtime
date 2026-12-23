"""用两份季报生成研究摘要。读取超时可以重读原资料，保存报告后丢失回执则要先核实写入结果。"""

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
    """使用相同的计量单位计算季度收入增速和毛利率变化，在报告里保留两份资料的标识。"""
    def margin(row: dict[str, int]) -> float:
        """取当季收入为分母。"""
        return (row["revenue"] - row["cost"]) / row["revenue"]

    growth = (second["revenue"] - first["revenue"]) / first["revenue"]
    change = (margin(second) - margin(first)) * 100
    return (f"Q1 to Q2 revenue {first['revenue']} -> {second['revenue']} ({growth:+.1%}). "
            f"Gross margin {margin(first):.1%} -> {margin(second):.1%} ({change:+.1f} pp).")


async def research(folder: Path, reports: sqlite3.Connection) -> None:
    """恢复时重新打开日志。报告服务另行计数，并允许重复写入，以便发现多保存的报告。"""
    reports.execute("CREATE TABLE reports(id INTEGER PRIMARY KEY, ref TEXT, body TEXT)")
    reads: list[tuple[str, str]] = []

    async def fetch(quarter: str, ref: str) -> str:
        """第二份资料首次读取超时，恢复时允许重读同一版本。"""
        reads.append((quarter, ref))
        if quarter == "Q2" and len(reads) == 2:
            raise TimeoutError("Q2 read timed out")
        return json.dumps(STATEMENTS[quarter])

    async def run(verify: bool = False) -> str:
        """由应用按资料和报告的版本确定业务键。同一版本的计算不写入外部服务，可以重复执行。"""
        execute = partial(ToolExecutor(folder / "calls.db").execute, scope="sample/company-a/revision-1")
        rows = []
        for quarter in STATEMENTS:
            data = await execute(key=quarter, tool="fetch", arguments={"quarter": quarter},
                                 invoke=partial(fetch, quarter), recovery="safe_retry")
            rows.append(json.loads(data))
        body = summarize(*rows)

        async def publish(ref: str) -> str:
            """报告已经保存，调用方却没有收到编号。此时直接重发可能生成第二份报告。"""
            with reports:
                reports.execute("INSERT INTO reports(ref, body) VALUES (?, ?)", (ref, body))
            raise ConnectionError("Report committed, reply lost")

        async def lookup(ref: str) -> str | None:
            """按执行标识查找原报告。只有找到唯一记录且正文与本期计算相符，才能确认原编号。"""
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
