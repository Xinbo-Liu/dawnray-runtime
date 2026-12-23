"""对照 SQLite 中的登记记录和模型实际收到的请求，检查在不同阶段失去权限后能否安全恢复。"""

import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from dawnray_runtime import JobStatus, RuntimeConfiguration, RuntimeEngine, RuntimeLimits, dumps_snapshot, loads_snapshot
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.local import AllowAllAccess, LocalTools, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelMessage, ModelTurn
from dawnray_runtime.sqlite import SQLiteJournal


class DenyAt(AllowAllAccess):
    """在登记前、登记后和模型返回后分别中断第一轮的权限检查，覆盖请求发出前后的情况。"""

    def __init__(self, check_number, error):
        self.remaining = check_number
        self.error = error

    async def check(self, job):
        self.remaining -= 1
        if not self.remaining:
            raise self.error


class ModelAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    """用独立回调记录模型实际收到的请求，再与日志中的计数和事件比对。"""

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        answer = ModelMessage(role=MessageRole.ASSISTANT, content_text="ok")
        self.produce = Mock(return_value=ModelTurn(message=answer))

    def engine(self, state, journal, access, **options):
        """用保存的任务状态新建引擎，共享外部计数器以核对模型实际调用次数。"""
        return RuntimeEngine(state, journal=journal, model=ScriptedModel(self.produce),
                             tools=LocalTools(), authorization=access, **options)

    def request_payloads(self, path):
        """从独立连接按提交顺序读取模型登记原文。"""
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute("SELECT payload_json FROM dawnray_events WHERE kind='model_started' ORDER BY version")
            return [row[0] for row in rows]

    def test_request_log_limit_rejects_invalid_values(self):
        state = RuntimeConfiguration().start("job", "review")
        path = self.directory / "invalid.db"
        for value in (-1, False, True, 1.0, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.engine(state, SQLiteJournal(path), AllowAllAccess(), log_first_n_model_requests=value)
        self.assertFalse(path.exists())

    async def test_denied_between_registration_and_dispatch(self):
        for exc in (PermissionError, RuntimeExecutionInterrupted):
            for limit in (1, 2):
                with self.subTest(exc=exc, limit=limit):
                    self.produce.reset_mock()
                    path = self.directory / f"{exc.__name__}-{limit}.db"
                    state = RuntimeConfiguration(limits=RuntimeLimits(model_calls=limit)).start("job", "review")
                    denial = exc("denied")
                    with self.assertRaises(exc) as raised:
                        await self.engine(state, SQLiteJournal(path), DenyAt(2, denial)).run()
                    self.assertIs(raised.exception, denial)
                    self.produce.assert_not_called()
                    owner = SQLiteJournal(path)
                    saved = await owner.load("job")
                    self.assertEqual(saved, replace(state, model_calls=1))
                    with closing(sqlite3.connect(path)) as db:
                        events = db.execute("SELECT kind, payload_json FROM dawnray_events ORDER BY version").fetchall()
                    self.assertEqual([kind for kind, _ in events], ["model_started", "model_failed"])
                    self.assertEqual(json.loads(events[0][1])["messages"][0]["content_text"], "review")
                    self.assertEqual(json.loads(events[-1][1]), {"dispatched": False, "reason": "model_not_dispatched"})
                    resumed = await self.engine(saved, owner, AllowAllAccess(), log_first_n_model_requests=1).run()
                    self.assertEqual(self.request_payloads(path), [events[0][1]] + ["{}"] * (limit - 1))
                    self.assertEqual(resumed.deadline_unix, state.deadline_unix)
                    self.assertEqual((resumed.model_calls, self.produce.call_count), (limit, limit - 1))
                    job = resumed.job("job")
                    if limit == 1:
                        self.assertEqual((job.status, job.reason), (JobStatus.BLOCKED, "model_calls_exhausted"))
                    else:
                        self.assertIs(job.status, JobStatus.COMPLETED)

    async def test_restart_rejects_a_cleared_inflight_marker(self):
        """模型已生成回复，但应用拒绝返回结果。单独清除快照中的请求标记不能让引擎再发一次请求。"""
        path = self.directory / "inflight.db"
        state = RuntimeConfiguration().start("job", "review")
        with self.assertRaises(PermissionError):
            await self.engine(state, SQLiteJournal(path), DenyAt(3, PermissionError())).run()
        self.produce.assert_called_once()
        with closing(sqlite3.connect(path)) as db:
            version, raw = db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchone()
            events = db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall()
            snapshot = loads_snapshot(raw)
            job = snapshot.job("job")
            self.assertTrue(job.model_inflight)
            changed = dumps_snapshot(replace(snapshot, jobs=(replace(job, model_inflight=False),)))
            with db:
                db.execute("UPDATE dawnray_snapshots SET snapshot=?", (changed,))
            journal = SQLiteJournal(path)
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                saved = await journal.load("job")
                await self.engine(saved, journal, AllowAllAccess()).run()
            self.produce.assert_called_once()
            self.assertEqual(db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall(),
                             [(version, changed)])
            self.assertEqual(db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall(), events)

    async def test_catalog_denial_after_registration_is_also_before_dispatch(self):
        """即使授权检查通过，重新读取可用工具时仍可能被拒绝。此时模型尚未收到请求。"""
        path = self.directory / "catalog.db"
        state = RuntimeConfiguration().start("job", "review")
        denial = PermissionError("tool scope revoked")
        tools = LocalTools()
        tools.definitions = Mock(side_effect=[(), denial])
        engine = RuntimeEngine(state, model=ScriptedModel(self.produce), tools=tools,
                               journal=SQLiteJournal(path), authorization=AllowAllAccess())
        with self.assertRaises(PermissionError) as raised:
            await engine.run()
        self.assertIs(raised.exception, denial)
        self.produce.assert_not_called()
        journal = SQLiteJournal(path)
        saved = await journal.load("job")
        self.assertEqual(saved, replace(state, model_calls=1))
        result = await self.engine(saved, journal, AllowAllAccess()).run()
        self.assertIs(result.job("job").status, JobStatus.COMPLETED)
        self.produce.assert_called_once()

    async def test_false_authorization_does_not_grant_model_access(self):
        class Access:
            async def check(self, job):
                return False

        path = self.directory / "denied.db"
        with self.assertRaises(PermissionError):
            await self.engine(RuntimeConfiguration().start("job", "review"), SQLiteJournal(path), Access()).run()
        self.produce.assert_not_called()
        self.assertFalse(path.exists())

    async def test_initial_denial_cancellation_and_post_dispatch_denial(self):
        state = RuntimeConfiguration().start("job", "review")
        for step, error in ((1, PermissionError()), (2, asyncio.CancelledError()), (3, PermissionError())):
            with self.subTest(step=step):
                self.produce.reset_mock()
                path = self.directory / f"check-{step}.db"
                with self.assertRaises(type(error)):
                    await self.engine(state, SQLiteJournal(path), DenyAt(step, error)).run()
                owner = SQLiteJournal(path)
                saved = await owner.load("job")
                if step == 1:
                    self.assertIsNone(saved)
                else:
                    self.assertTrue(saved.job("job").model_inflight)
                    resumed = await self.engine(saved, owner, AllowAllAccess()).run()
                    self.assertEqual(resumed.job("job").reason, "model_result_unknown")
                self.assertEqual(self.produce.call_count, int(step == 3))

    async def test_restart_during_final_generation_or_correction(self):
        """省略请求正文后中断，再用默认设置恢复。首次生成最终正文时可以重发，修订结果未知时仍须暂停。"""
        for correcting in (False, True):
            with self.subTest(correcting=correcting):
                self.produce.reset_mock()
                path = self.directory / f"response-{correcting}.db"
                state = RuntimeConfiguration().start("job", "review")
                job = replace(state.job("job"), response_context_json="{}", correcting_response=correcting)
                state = replace(state, jobs=(job,), model_calls=int(correcting))
                with self.assertRaises(asyncio.CancelledError):
                    await self.engine(state, SQLiteJournal(path), DenyAt(2, asyncio.CancelledError()),
                                      log_first_n_model_requests=0).run()
                self.produce.assert_not_called()
                owner = SQLiteJournal(path)
                saved = await owner.load("job")
                self.assertEqual(saved.job("job"), replace(job, model_inflight=True))
                resumed = await self.engine(saved, owner, AllowAllAccess()).run()
                self.assertEqual(resumed.model_calls, 2)
                starts = self.request_payloads(path)
                if correcting:
                    self.assertEqual(starts, ["{}"])
                    self.produce.assert_not_called()
                    self.assertIs(resumed.job("job").status, JobStatus.BLOCKED)
                    self.assertEqual(resumed.job("job").reason, "model_result_unknown")
                else:
                    initial, retry = starts
                    self.assertEqual(initial, "{}")
                    self.assertEqual(json.loads(retry)["messages"][0]["content_text"], "review")
                    self.produce.assert_called_once()
                    self.assertEqual(self.produce.call_args.args[0].tools, ())
                    self.assertIs(resumed.job("job").status, JobStatus.COMPLETED)

    async def test_deadline_expires_during_authorization(self):
        """权限检查返回拒绝时若任务已到期，就不能再补写这次请求的事件。"""
        state = RuntimeConfiguration().start("job", "review")
        path = self.directory / "expired.db"
        clock = Mock(return_value=state.deadline_unix - 60)

        class ExpiringAccess(AllowAllAccess):
            async def check(self, job):
                if job.model_inflight:
                    clock.return_value = state.deadline_unix
                    raise PermissionError("late denial")

        engine = RuntimeEngine(state, model=ScriptedModel(self.produce), tools=LocalTools(),
                               journal=SQLiteJournal(path), authorization=ExpiringAccess(), clock=clock)
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await engine.run()
        saved = await SQLiteJournal(path).load("job")
        self.assertTrue(saved.job("job").model_inflight)
        self.assertEqual(saved.model_calls, 1)
        self.produce.assert_not_called()

    async def test_parent_finishes_while_child_is_waiting_for_authorization(self):
        """即使子任务把取消转成迟到的拒绝，也不能改写父任务已保存的结束状态。"""
        entered, denied = asyncio.Event(), asyncio.Event()
        state = RuntimeConfiguration().start("root", "review")
        child = replace(state.job("root"), job_ref="child", parent_ref="root",
                        created_by_call_ref="delegate", depth=1)
        state = replace(state, jobs=(*state.jobs, child), delegations=1)
        path = self.directory / "parent.db"

        class DelayedAccess(AllowAllAccess):
            async def check(self, job):
                if job.job_ref == "child" and job.model_inflight:
                    entered.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        denied.set()
                        raise PermissionError("late denial")

        class ParentModel(ScriptedModel):
            async def generate_turn(self, request):
                await entered.wait()
                return await super().generate_turn(request)

        engine = RuntimeEngine(state, model=ParentModel(self.produce), tools=LocalTools(),
                               journal=SQLiteJournal(path), authorization=DelayedAccess())
        async with asyncio.timeout(5):
            result = await engine.run()
        self.assertTrue(denied.is_set())
        self.assertIs(result.job("root").status, JobStatus.COMPLETED)
        self.assertIs(result.job("child").status, JobStatus.CANCELLED)
        self.assertEqual(await SQLiteJournal(path).load("root"), result)
        self.produce.assert_called_once()
        with closing(sqlite3.connect(path)) as db:
            events = db.execute("SELECT kind FROM dawnray_events WHERE job_ref='child'").fetchall()
        self.assertEqual(events, [("model_started",)])

    async def test_uncertain_commit_requires_reload(self):
        """丢失确认时，数据库可能已写入，也可能没有。两种情况都必须重读，不能只依据内存判断。"""
        class InterruptedJournal(SQLiteJournal):
            async def save(self, snapshot, event, *, expected=None):
                if event.kind != "model_failed":
                    return await super().save(snapshot, event, expected=expected)
                if not committed:
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(snapshot, event, expected=expected)
                raise OSError("lost acknowledgement")

        for committed in (False, True):
            with self.subTest(committed=committed):
                path = self.directory / f"commit-{committed}.db"
                state = RuntimeConfiguration().start("job", "review")
                runtime = self.engine(state, InterruptedJournal(path), DenyAt(2, PermissionError()))
                reason = "journal_commit_unknown" if committed else "journal_stale_writer"
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                    await runtime.run()
                self.assertTrue(runtime.snapshot.job("job").model_inflight)
                self.produce.assert_not_called()
                owner = SQLiteJournal(path)
                saved = await owner.load("job")
                self.assertEqual(saved.job("job").model_inflight, not committed)
                resumed = await self.engine(saved, owner, AllowAllAccess()).run()
                self.assertEqual(self.produce.call_count, int(committed))
                self.assertIs(resumed.job("job").status, JobStatus.COMPLETED if committed else JobStatus.BLOCKED)
                self.produce.reset_mock()
