"""用真实 SQLite 文件验证运行进度、版本冲突和事务回滚。"""

import asyncio
import sqlite3
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget
from dawnray_runtime.local import AllowAllAccess, LocalTools, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelMessage, ModelTurn
from dawnray_runtime.snapshot import dumps_snapshot
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import RuntimeEvent


class SQLiteTests(unittest.IsolatedAsyncioTestCase):
    """独立日志实例共享同一文件，测试不依赖进程内缓存。"""

    def setUp(self) -> None:
        """每个用例使用独立文件与受理快照。"""
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "进度.db"
        self.snapshot = RuntimeConfiguration().start("a", "汇总")
        self.event = RuntimeEvent("accepted", "a")

    async def test_engine_roundtrip(self) -> None:
        """初始事件和引擎的全部提交按版本连续保存，重开时可读到终态。"""
        journal = SQLiteJournal(self.path)
        self.assertIsNone(await journal.load("a"))
        await journal.save(self.snapshot, self.event)
        turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="完成"))
        result = await RuntimeEngine(
            self.snapshot, model=ScriptedModel(lambda request: turn), tools=LocalTools(),
            journal=journal, authorization=AllowAllAccess(),
        ).run()
        self.assertEqual(result, await SQLiteJournal(self.path).load("a"))
        with closing(sqlite3.connect(self.path)) as db:
            events = db.execute("SELECT version, kind FROM dawnray_events ORDER BY version").fetchall()
        self.assertEqual(events, [(1, "accepted"), (2, "model_started"), (3, "model_completed"), (4, "job_finished")])

    async def test_locked_read_expires_before_unlock_and_cannot_authorize_a_write(self) -> None:
        """外层截止先于独占锁释放。超时实例不能发布写入，新实例仍然可以接管。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        journal = SQLiteJournal(self.path)
        with closing(sqlite3.connect(self.path)) as owner:
            owner.execute("BEGIN EXCLUSIVE")
            async with asyncio.timeout(2):
                with bind_execution_budget(ExecutionBudget(monotonic() + 0.1)):
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                        await journal.load("a")
            self.assertTrue(owner.in_transaction)
            owner.rollback()
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
            await journal.save(self.snapshot, self.event, expected=self.snapshot)
        self.assertEqual(await SQLiteJournal(self.path).load("a"), self.snapshot)

    async def test_cancelled_read_closes_the_live_connection_before_returning(self) -> None:
        """取消恰好落在读取已打开连接时，退出前须关闭连接并丢弃读到的版本。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        loop = asyncio.get_running_loop()
        opened, release, closed = asyncio.Event(), Event(), Event()

        class Reader(SQLiteJournal):
            @contextmanager
            def _connection(self, *, timeout):
                with super()._connection(timeout=timeout) as db:
                    loop.call_soon_threadsafe(opened.set)
                    if not release.wait(2):
                        raise AssertionError("未收到释放信号")
                    yield db
                closed.set()

        journal = Reader(self.path)
        reading = asyncio.create_task(journal.load("a"))
        try:
            await asyncio.wait_for(opened.wait(), timeout=2)
            reading.cancel()
            await asyncio.sleep(0)
            self.assertFalse(reading.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await reading
        self.assertTrue(closed.is_set())
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
            await journal.save(self.snapshot, self.event, expected=self.snapshot)

    async def test_temporary_lock_allows_a_read_after_unlock(self) -> None:
        """遇到真实的读锁冲突后释放锁，仍有预算的读取可以取得已保存版本。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        loop = asyncio.get_running_loop()
        blocked = asyncio.Event()

        class Reader(SQLiteJournal):
            def _read(self, root_ref):
                try:
                    return super()._read(root_ref)
                except sqlite3.OperationalError:
                    loop.call_soon_threadsafe(blocked.set)
                    raise

        with closing(sqlite3.connect(self.path)) as owner:
            owner.execute("BEGIN EXCLUSIVE")
            async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                with bind_execution_budget(ExecutionBudget(monotonic() + 2)):
                    reading = group.create_task(Reader(self.path).load("a"))
                await blocked.wait()
                owner.rollback()
        self.assertEqual(reading.result(), self.snapshot)

    async def test_conflicting_and_cross_root_writes(self) -> None:
        """首次重复插入、旧执行者和跨任务事件均不得覆盖最新进度。"""
        writer, other = SQLiteJournal(self.path), SQLiteJournal(self.path)
        await writer.save(self.snapshot, self.event)
        self.assertEqual(self.snapshot, await other.load("a"))
        updated = replace(self.snapshot, model_calls=1)
        await writer.save(updated, RuntimeEvent("model_started", "a"), expected=self.snapshot)
        for stale in (writer, other, SQLiteJournal(self.path)):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                await stale.save(self.snapshot, self.event, expected=self.snapshot)
        foreign = RuntimeEvent("accepted", "b")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_root_invalid"):
            await writer.save(updated, foreign)
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_root_invalid"):
            await writer.save(RuntimeConfiguration().start("b", "独立任务"), foreign)
        self.assertEqual(updated, await SQLiteJournal(self.path).load("a"))

    async def test_event_failure_rolls_back_snapshot(self) -> None:
        """事件写入失败时，已执行的快照更新随事务回滚。"""
        journal = SQLiteJournal(self.path)
        await journal.save(self.snapshot, self.event)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER refuse BEFORE INSERT ON dawnray_events
                          BEGIN SELECT RAISE(ABORT, 'event failed'); END""")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
            await journal.save(replace(self.snapshot, model_calls=1), RuntimeEvent("model_started", "a"),
                               expected=self.snapshot)
        self.assertEqual(self.snapshot, await SQLiteJournal(self.path).load("a"))

    async def test_misfiled_snapshot_is_not_a_new_task(self) -> None:
        """底层存储错放另一任务的快照时拒绝恢复。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        wrong = RuntimeConfiguration().start("b", "独立任务")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_snapshots SET snapshot=?", (dumps_snapshot(wrong),))
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await SQLiteJournal(self.path).load("a")
