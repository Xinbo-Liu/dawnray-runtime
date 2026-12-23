"""在不同步骤让进程真正退出，再对照服务端记录，检查何时能从原进度继续、何时必须停止。"""

import asyncio
import json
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

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import inspect_expired, read_tool_history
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
    # 模拟服务已确认本次请求结束，之后不会再产生写入。
    return "posted" if any(saved for _, saved in rows) else NotApplied()


async def crash(folder, stage):
    """只让子进程立即退出，保留父进程从磁盘读取进度并继续执行。"""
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
        if (stage, event.kind) in {("registered", "tool_started"), ("complete", "tool_completed"),
                                   ("reconciled", "tool_reconciled")}:
            os._exit(42)

    with patch.object(SQLiteJournal, "save", save):
        try:
            await execute(folder, invoke)
        except TimeoutError:
            await execute(folder, invoke, reconcile=lambda ref: lookup(folder, ref))
    raise AssertionError("未命中进程退出点")


class RecoveryMatrixTests(unittest.TestCase):
    """在同一中断位置比较不同的恢复条件，操作次数以外部服务的独立记录为准。"""

    def test_exit_after_registration_does_not_imply_dispatch(self):
        """登记提交后立即退出，处理器尚未执行。读取日志和核实结果都不能触发工具调用。"""
        with TemporaryDirectory() as path:
            folder = Path(path)
            self.interrupt(folder, "registered")
            self.assertFalse((folder / "service.db").exists())
            asyncio.run(self.inspect_registered(folder))
            self.assertFalse((folder / "service.db").exists())

    def interrupt(self, folder, stage):
        """每个真实退出点都必须命中，不能把任意崩溃视为成功。"""
        mode = ["-I"] if sys.flags.isolated else []
        worker = subprocess.run([sys.executable, *mode, "-B", __file__, "--worker", str(folder), stage], timeout=15)
        self.assertEqual(worker.returncode, 42, stage)

    async def inspect_registered(self, folder):
        journal = folder / "journal.db"
        options = dict(target=OperationTarget(scope="reviews", key="comment", tool="post", arguments={"text": "通过"}),
                       authorize=AsyncMock(return_value=None), timeout_seconds=2)
        history = await read_tool_history(journal, **options)
        event, = history.events
        self.assertEqual((event.kind, event.attempt.attempts), ("tool_started", 1))
        lookup = AsyncMock(return_value=None)
        with patch("dawnray_runtime.inspection.time", return_value=10**12):
            result = await inspect_expired(journal, lookup=lookup, **options)
        lookup.assert_awaited_once_with(event.attempt.execution_ref)
        self.assertEqual((result.status, result.attempt_ref), ("unknown", event.attempt.attempt_ref))
        self.assertEqual(await read_tool_history(journal, **options), history)

    def test_interrupted_workers(self):
        """每个中断位置只启动一次子进程，再为每种恢复条件复制一份独立的数据，确保起点相同。"""
        for stage in ("before", "after", "complete", "reconciled"):
            with TemporaryDirectory() as path:
                original = Path(path)
                self.interrupt(original, stage)
                self.assertEqual([saved for _, saved in effects(original)], [int(stage != "before")])
                for condition in ("normal", "unknown", "deny", "conflict", "policy",
                                  "preview", "future", "corrupt", "changed"):
                    with self.subTest(stage=stage, condition=condition), TemporaryDirectory() as target:
                        folder = Path(target)
                        for db in original.glob("*.db"):
                            shutil.copyfile(db, folder / db.name)
                        asyncio.run(self.recover(folder, stage, condition))

    async def recover(self, folder, stage, condition):
        """对照恢复条件、服务实际写入次数、复用的回执和日志中的最终计数。"""
        before = effects(folder)
        blocked = stage in {"before", "after"}
        unexpected = AsyncMock(side_effect=AssertionError("unexpected dispatch"))
        if condition in {"preview", "future", "corrupt", "changed"}:
            # 不能用空库代替读取失败。保留原操作键、提交序号和全部历史事件。
            with closing(sqlite3.connect(folder / "journal.db")) as db:
                version, raw = db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchone()
                envelope = json.loads(raw)
                if condition == "changed":
                    # 快照仍符合 v1 格式，但改动可能让未知写入绕过核实，或让已完成的操作指向另一个执行标识。
                    attempt = envelope["snapshot"]["jobs"][0]["calls"][0]
                    if blocked:
                        attempt["absent_through"] = attempt["attempts"]
                    else:
                        attempt["execution_ref"] = "another-execution"
                    payload = json.dumps(envelope)
                    loads_snapshot(payload)
                else:
                    bad = {"preview": envelope["snapshot"], "future": {**envelope, "format_version": 2},
                           "corrupt": {**envelope, "snapshot": {}}}[condition]
                    payload = json.dumps(bad)
                with db:
                    db.execute("UPDATE dawnray_snapshots SET snapshot=?", (payload,))
                events = db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall()
                reason = ("journal_snapshot_unsupported" if condition in {"preview", "future"}
                          else "journal_read_failed")
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                    await execute(folder, unexpected, reconcile=unexpected)
                unexpected.assert_not_called()
                self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                                 [(version, payload)])
                self.assertEqual(db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall(), events)
            self.assertEqual(effects(folder), before)
            return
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
        history = await read_tool_history(folder / "journal.db", timeout_seconds=2, authorize=AsyncMock(return_value=None),
                                          target=OperationTarget(scope="reviews", key="comment", tool="post",
                                                                 arguments={"text": "通过"}))
        starts = [e.attempt for e in history.events if e.kind == "tool_started"]
        self.assertEqual([item.execution_ref for item in starts], [ref for ref, _ in rows])
        self.assertEqual(len({item.attempt_ref for item in starts}), len(rows))
        self.assertEqual(history.events[-1].attempt.attempt_ref, job.calls[0].attempt_ref)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        asyncio.run(crash(Path(sys.argv[2]), sys.argv[3]))
    else:
        unittest.main()
