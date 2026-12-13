"""在四种真实进程退出点分别验证五种接管条件，按外部记录计数。"""

import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown
from dawnray_runtime.snapshot import loads_snapshot
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import JobStatus


def effects(folder):
    """外部服务独立存储，故意允许重复写入。"""
    with closing(sqlite3.connect(folder / "service.db")) as db:
        return db.execute("SELECT ref, committed FROM effects ORDER BY rowid").fetchall()


async def execute(folder, invoke, **options):
    request = dict(scope="reviews", key="comment", tool="post", arguments={"text": "通过"}, invoke=invoke)
    return await ToolExecutor(folder / "journal.db").execute(**(request | options))


def record(folder, ref, committed):
    with closing(sqlite3.connect(folder / "service.db")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS effects(ref TEXT, committed INT)")
        db.execute("INSERT INTO effects VALUES(?, ?)", (ref, committed))


async def lookup(folder, ref):
    rows = effects(folder)
    if not rows or any(key != ref for key, _ in rows):
        raise AssertionError("外部记录身份不一致")
    # 模拟服务能确认本次请求已结束且不会迟到。
    return "posted" if any(saved for _, saved in rows) else NotApplied()


async def crash(folder, stage):
    """只在子进程执行硬退出，让父进程从磁盘接管。"""
    async def invoke(ref):
        record(folder, ref, stage != "before")
        if stage in {"before", "after"}:
            os._exit(42)
        if stage == "reconciled":
            raise TimeoutError("lost")
        return "posted"

    original = SQLiteJournal.save

    async def save(journal, state, event, *, expected):
        await original(journal, state, event, expected=expected)
        if (stage, event.kind) in {("complete", "tool_completed"), ("reconciled", "tool_reconciled")}:
            os._exit(42)

    with patch.object(SQLiteJournal, "save", save):
        try:
            await execute(folder, invoke)
        except TimeoutError:
            await execute(folder, invoke, reconcile=lambda ref: lookup(folder, ref))
    raise AssertionError("未命中进程退出点")


class RecoveryMatrixTests(unittest.TestCase):
    def test_interrupted_workers(self):
        """每个退出点只启动一次子进程，五个独立副本分别接管同一个故障现场。"""
        for stage in ("before", "after", "complete", "reconciled"):
            with TemporaryDirectory() as path:
                original = Path(path)
                mode = ["-I"] if sys.flags.isolated else []
                worker = subprocess.run([sys.executable, *mode, "-B", __file__, "--worker", path, stage], timeout=15)
                self.assertEqual(worker.returncode, 42, stage)
                self.assertEqual([saved for _, saved in effects(original)], [int(stage != "before")])
                for condition in ("normal", "unknown", "deny", "conflict", "policy"):
                    with self.subTest(stage=stage, condition=condition), TemporaryDirectory() as target:
                        folder = Path(target)
                        for db in original.glob("*.db"):
                            shutil.copyfile(db, folder / db.name)
                        asyncio.run(self.recover(folder, stage, condition))

    async def recover(self, folder, stage, condition):
        """检查接管前置条件、真实写入次数、回执复用及最终账本。"""
        before = effects(folder)
        blocked = stage in {"before", "after"}
        unexpected = AsyncMock(side_effect=AssertionError("unexpected dispatch"))
        if condition == "deny":
            with self.assertRaises(PermissionError):
                await execute(folder, unexpected, authorize=AsyncMock(side_effect=PermissionError()))
        elif condition == "conflict":
            with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                await execute(folder, unexpected, arguments={"text": "冲突"})
        elif condition in {"unknown", "policy"}:
            options = (dict(reconcile=AsyncMock(return_value=None)) if condition == "unknown"
                       else dict(recovery="safe_retry"))
            if blocked:
                with self.assertRaises(ToolOutcomeUnknown):
                    await execute(folder, unexpected, **options)
            else:
                self.assertEqual(await execute(folder, unexpected, **options), "posted")
        self.assertEqual(effects(folder), before)

        async def retry(ref):
            self.assertEqual(stage, "before")
            record(folder, ref, True)
            return "posted"

        result = await execute(folder, retry, reconcile=lambda ref: lookup(folder, ref))
        self.assertEqual(result, "posted")
        self.assertEqual(await execute(folder, unexpected), result)
        unexpected.assert_not_called()
        rows = effects(folder)
        self.assertEqual([saved for _, saved in rows], [0, 1] if stage == "before" else [1])
        with closing(sqlite3.connect(folder / "journal.db")) as db:
            snapshot = loads_snapshot(db.execute("SELECT snapshot FROM dawnray_snapshots").fetchone()[0])
        job = snapshot.jobs[0]
        self.assertEqual(job.status, JobStatus.COMPLETED)
        self.assertEqual(job.calls[0].result.content_text, result)
        self.assertEqual(job.calls[0].attempts, len(rows))
        self.assertEqual(snapshot.tool_calls, len(rows))
        self.assertEqual({ref for ref, _ in rows}, {job.calls[0].reference})


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        asyncio.run(crash(Path(sys.argv[2]), sys.argv[3]))
    else:
        unittest.main()
