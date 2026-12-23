"""用真实 SQLite 文件验证运行进度、版本冲突和事务回滚。"""

import asyncio
import json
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
        """每个测试从独立文件和任务刚受理时的快照开始，避免复用其他测试保存的进度。"""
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
        """如果等待独占锁时上层任务已经超时，原实例就不能再写入。新实例仍可重新加载进度。"""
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
        """在读取连接已打开时取消操作。退出前必须关闭连接，并丢弃这次读到的版本。"""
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
            # 即使先超时又收到显式取消，也必须等连接关闭后再退出。
            for _ in range(2):
                reading.cancel()
                await asyncio.sleep(0)
            done, _ = await asyncio.wait((reading,), timeout=0.05)
            self.assertFalse(done)
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await reading
        self.assertTrue(closed.is_set())
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
            await journal.save(self.snapshot, self.event, expected=self.snapshot)

    async def test_temporary_lock_allows_a_read_after_unlock(self) -> None:
        """先让读取遇到实际的锁冲突，再释放锁。只要仍有时间，就应该能读到已保存的版本。"""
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

    async def test_extended_busy_codes_retry_only_the_read(self) -> None:
        """WAL 恢复和并发快照冲突允许重开读事务，其他错误不能被重试掩盖。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)

        class Reader(SQLiteJournal):
            attempts = 0

            def _read(self, root_ref):
                self.attempts += 1
                if self.attempts == 1:
                    error = sqlite3.OperationalError("temporary read failure")
                    error.sqlite_errorcode = code
                    raise error
                return super()._read(root_ref)

        for code in (sqlite3.SQLITE_BUSY_RECOVERY, sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_IOERR_READ):
            with self.subTest(code=code):
                reader = Reader(self.path)
                if code == sqlite3.SQLITE_IOERR_READ:
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await reader.load("a")
                    self.assertEqual(reader.attempts, 1)
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
                        await reader.save(self.snapshot, self.event, expected=self.snapshot)
                else:
                    self.assertEqual(await reader.load("a"), self.snapshot)
                    self.assertEqual(reader.attempts, 2)

    async def test_conflicting_and_cross_root_writes(self) -> None:
        """无论是重复创建任务、使用旧版本续写，还是写入其他任务的事件，都不能覆盖最新进度。"""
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

    async def test_same_version_replacement_cannot_be_overwritten(self) -> None:
        """提交号相同也须匹配实际读到或刚刚提交的快照，冲突时保留磁盘内容。"""
        writer = SQLiteJournal(self.path)
        await writer.save(self.snapshot, self.event)
        with closing(sqlite3.connect(self.path)) as db:
            original = dumps_snapshot(self.snapshot)
            cases = {"different": dumps_snapshot(replace(self.snapshot, model_calls=2)),
                     "reformatted": original + "\n", "unsupported": '{"format_version":2}',
                     "incomplete": '{"format_version":1}'}
            for kind, payload in cases.items():
                with self.subTest(kind=kind):
                    with db:
                        db.execute("UPDATE dawnray_snapshots SET snapshot=?", (payload,))
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                        await writer.save(replace(self.snapshot, model_calls=1), self.event, expected=self.snapshot)
                    self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                                     [(1, payload)])
                    self.assertEqual(db.execute("SELECT version FROM dawnray_events").fetchall(), [(1,)])
                    with db:
                        db.execute("UPDATE dawnray_snapshots SET snapshot=?", (original,))
                    writer = SQLiteJournal(self.path)
                    self.assertEqual(await writer.load("a"), self.snapshot)

    async def test_latest_event_changes_block_restart_and_rollback_append(self) -> None:
        """即使没有保存模型请求正文，改动登记事件或摘要也必须阻止新进程恢复或续写。"""
        job = replace(self.snapshot.job("a"), model_inflight=True)
        registered = replace(self.snapshot, model_calls=1, jobs=(job,))
        for change in ("UPDATE dawnray_events SET kind='cancelled'",
                       "UPDATE dawnray_events SET payload_json='{\"count\":1}'",
                       "UPDATE dawnray_events SET commit_digest=zeroblob(length(commit_digest))"):
            with self.subTest(change=change), TemporaryDirectory() as folder:
                path = Path(folder) / "journal.db"
                writer, reader = SQLiteJournal(path), SQLiteJournal(path)
                await writer.save(registered, RuntimeEvent("model_started", "a"))
                self.assertEqual(await reader.load("a"), registered)
                with closing(sqlite3.connect(path)) as db:
                    with db:
                        db.execute(change)
                    events = db.execute("SELECT * FROM dawnray_events").fetchall()
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await SQLiteJournal(path).load("a")
                    for owner in (writer, reader):
                        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                            await owner.save(replace(self.snapshot, model_calls=1), RuntimeEvent("model_failed", "a"),
                                             expected=registered)
                    self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                                     [(1, dumps_snapshot(registered))])
                    self.assertEqual(db.execute("SELECT * FROM dawnray_events").fetchall(), events)

    async def test_previous_digest_cannot_confirm_an_identical_later_commit(self) -> None:
        """相邻两次快照和事件内容相同，旧摘要仍不能替代新提交的摘要。"""
        journal = SQLiteJournal(self.path)
        await journal.save(self.snapshot, self.event)
        await journal.save(self.snapshot, self.event, expected=self.snapshot)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_events SET commit_digest="
                       "(SELECT commit_digest FROM dawnray_events WHERE version=1) WHERE version=2")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await SQLiteJournal(self.path).load("a")

    async def test_missing_commit_digest_cannot_be_backfilled_from_unverified_data(self) -> None:
        """无摘要的 v1 日志无法证明内容一致。无版本快照仍应报告格式不受支持。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("ALTER TABLE dawnray_events DROP COLUMN commit_digest")
            raw = dumps_snapshot(self.snapshot)
            for payload, reason in ((raw, "journal_read_failed"),
                                    (json.dumps(json.loads(raw)["snapshot"]), "journal_snapshot_unsupported")):
                with self.subTest(reason=reason):
                    with db:
                        db.execute("UPDATE dawnray_snapshots SET snapshot=?", (payload,))
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                        await SQLiteJournal(self.path).load("a")
                    self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                                     [(1, payload)])
                    columns = [row[1] for row in db.execute("PRAGMA table_info(dawnray_events)")]
                    self.assertNotIn("commit_digest", columns)

    async def test_unchanged_formatted_snapshot_can_continue(self) -> None:
        """原始快照可能包含空白，未变更的有效 v1 不会被误报为冲突。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        pretty = json.dumps(json.loads(dumps_snapshot(self.snapshot)), indent=2)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_snapshots SET snapshot=?", (pretty,))
        journal = SQLiteJournal(self.path)
        before = await journal.load("a")
        updated = replace(before, model_calls=1)
        await journal.save(updated, self.event, expected=before)
        self.assertEqual(await SQLiteJournal(self.path).load("a"), updated)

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

    async def test_unsupported_snapshot_cannot_be_overwritten(self) -> None:
        """已存在的旧记录不能被当成首次保存，即使调用方复用了读取失败的实例。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        old = json.dumps(json.loads(dumps_snapshot(self.snapshot))["snapshot"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_snapshots SET snapshot=?", (old,))
        journal = SQLiteJournal(self.path)
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_snapshot_unsupported"):
            await journal.load("a")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
            await journal.save(self.snapshot, self.event)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(), [(1, old)])

    async def test_inconsistent_event_and_snapshot_heads_prevent_recovery(self) -> None:
        """仍有事件说明原操作曾经登记过。即使快照缺失，也不能把它当成新任务再执行一次。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        with closing(sqlite3.connect(self.path)) as db:
            for statement in ("UPDATE dawnray_snapshots SET version=2", "DELETE FROM dawnray_snapshots"):
                with self.subTest(statement=statement):
                    with db:
                        db.execute(statement)
                    journal = SQLiteJournal(self.path)
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await journal.load("a")
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_version_unavailable"):
                        await journal.save(self.snapshot, self.event)
                    self.assertEqual(db.execute("SELECT version FROM dawnray_events").fetchall(), [(1,)])

    async def test_direct_insert_cannot_reuse_a_root_with_only_later_events(self) -> None:
        """归档早期事件后，版本 1 可能已不存在。只要还有历史记录，首次保存就不能复用该任务标识。"""
        journal = SQLiteJournal(self.path)
        await journal.save(self.snapshot, self.event)
        await journal.save(self.snapshot, self.event, expected=self.snapshot)
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("DELETE FROM dawnray_events WHERE version=1")
                db.execute("DELETE FROM dawnray_snapshots")
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                await SQLiteJournal(self.path).save(self.snapshot, self.event)
            self.assertEqual(db.execute("SELECT * FROM dawnray_snapshots").fetchall(), [])
            self.assertEqual(db.execute("SELECT version FROM dawnray_events").fetchall(), [(2,)])

    async def test_save_rechecks_latest_event_in_the_write_transaction(self) -> None:
        """允许只保留最新事件。若加载后它也消失，续写必须回滚快照。"""
        journal = SQLiteJournal(self.path)
        await journal.save(self.snapshot, self.event)
        await journal.save(self.snapshot, self.event, expected=self.snapshot)
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("DELETE FROM dawnray_events WHERE version=1")
            resumed = SQLiteJournal(self.path)
            self.assertEqual(await resumed.load("a"), self.snapshot)
            with db:
                db.execute("DELETE FROM dawnray_events WHERE version=2")
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                await resumed.save(replace(self.snapshot, model_calls=1), self.event, expected=self.snapshot)
            self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                             [(2, dumps_snapshot(self.snapshot))])
            self.assertEqual(db.execute("SELECT * FROM dawnray_events").fetchall(), [])

    async def test_misfiled_snapshot_is_not_a_new_task(self) -> None:
        """底层存储错放另一任务的快照时拒绝恢复。"""
        await SQLiteJournal(self.path).save(self.snapshot, self.event)
        wrong = RuntimeConfiguration().start("b", "独立任务")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_snapshots SET snapshot=?", (dumps_snapshot(wrong),))
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await SQLiteJournal(self.path).load("a")
