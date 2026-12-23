"""用独立的 SQLite 连接核对工具历史，并检查查询过期写入时是否越权或改动了进度。"""

import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, patch

from dawnray_runtime import RuntimeEngine
from dawnray_runtime.context import ModelRequestContext
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget, execution_window
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import NativeTarget, inspect_expired, read_tool_history
from dawnray_runtime.native_model import HostToolObservation
from dawnray_runtime.snapshot import loads_snapshot
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import JobStatus, RuntimeEvent, ToolResult
from test_execution_recovery import Authorization, Model, Tools, call, handle_group_error, request_payload, snapshot, turn


class InspectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        """文件名含 URI 保留字符，读取时不能截断路径或注入连接选项。"""
        self.path = Path(self.enterContext(TemporaryDirectory())) / "核实 #1%20.db"
        self.target = OperationTarget(scope="private", key="secret-key", tool="post", arguments={"x": 1})
        self.invoke = AsyncMock(side_effect=TimeoutError("lost reply"))
        self.lookup = AsyncMock(return_value="comment-7")
        self.access = AsyncMock(return_value=None)

    async def execute(self, **options):
        return await ToolExecutor(self.path).execute(scope=self.target.scope, key=self.target.key,
            tool=self.target.tool, arguments=self.target.arguments, invoke=self.invoke, **options)

    def stored(self):
        """从独立连接核对快照原文和全部提交，包括摘要。"""
        with closing(sqlite3.connect(self.path)) as db:
            return (db.execute("SELECT * FROM dawnray_snapshots ORDER BY root_ref").fetchall(),
                    db.execute("SELECT * FROM dawnray_events ORDER BY root_ref, version").fetchall())

    async def pending(self, *, block=False):
        with self.assertRaises(TimeoutError):
            await self.execute()
        if block:
            with self.assertRaises(ToolOutcomeUnknown):
                await self.execute()
        return loads_snapshot(self.stored()[0][0][2])

    async def inspect(self, **kwargs):
        options = dict(target=self.target, authorize=self.access, lookup=self.lookup, timeout_seconds=2)
        return await inspect_expired(self.path, **(options | kwargs))

    async def history(self, **kwargs):
        options = dict(target=self.target, authorize=self.access, timeout_seconds=2)
        return await read_tool_history(self.path, **(options | kwargs))

    async def test_default_receipts_survive_model_turns_and_reopen(self):
        """两轮工具都只返回默认回执。最终快照已清空本批记录，仍应能用服务收到的执行标识找到两轮历史。"""
        sent = []

        class Provider(Tools):
            async def execute(self, job, request):
                record = job.record_for(request)
                sent.append((record.reference, record.attempt_ref))
                return ToolResult("private receipt", rejected=request.call_ref == "refused")

        turns = iter((turn(call("first", "read", {"secret": "private input"}), call("refused", "read")),
                      turn(call("last", "read")), turn(answer="done")))
        model = Model(lambda _: next(turns))
        state = snapshot()
        target = NativeTarget(root_ref=state.root_ref, job_ref=state.root_ref)
        await RuntimeEngine(state, model=model, tools=Provider(), authorization=Authorization(),
                            journal=SQLiteJournal(self.path)).run()
        reopened = await SQLiteJournal(self.path).load(state.root_ref)
        self.assertEqual(reopened.jobs[0].calls, ())
        history = await self.history(target=target)
        self.assertFalse(history.has_gap)
        self.assertNotIn("private", repr(history))
        self.assertEqual(len(set(sent)), 3)
        self.assertEqual([e.call_ref for e in history.events if e.attempt.rejected], ["refused"])
        self.assertEqual([(e.kind, e.attempt.execution_ref, e.attempt.attempt_ref) for e in history.events],
                         [(kind, *refs) for refs in sent for kind in ("tool_started", "tool_completed")])
        cursor, events = None, []
        while True:
            page = await self.history(target=target, cursor=cursor, limit=2)
            self.assertFalse(page.has_gap)
            events.extend(page.events)
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertEqual(tuple(events), history.events)

    async def test_long_task_limits_request_logs_without_losing_receipts(self):
        """首次登记保存包含应用观测和模型私有状态的完整输入。后续即使省略请求正文，仍应能查到全部工具回执。"""
        observation = HostToolObservation("source", "request-only")
        replies = [f"{index} " + "x" * 1024 for index in range(12)]

        class Provider(Tools):
            def request_context(self, job, definitions):
                return ModelRequestContext(host_observation=observation)

            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                return ToolResult(replies[int(request.call_ref)])

        refs = [str(i) for i in range(len(replies))]
        first = turn(call(refs[0], "read"))
        first = replace(first, message=replace(first.message, continuation_state='{"private":"续接"}'))
        turns = iter([first, *(turn(call(ref, "read")) for ref in refs[1:]), turn(answer="done")])
        model, tools = Model(lambda _: next(turns)), Provider()
        state = snapshot()
        result = await RuntimeEngine(state, model=model, tools=tools, authorization=Authorization(),
                                     journal=SQLiteJournal(self.path), log_first_n_model_requests=2).run()
        self.assertEqual(tools.calls, refs)
        self.assertEqual(model.requests[1].messages[1].continuation_state, first.message.continuation_state)
        self.assertEqual(model.requests[-1].host_observation, observation)
        self.assertEqual([m.content_text for m in model.requests[-1].messages if m.tool_ref == "read"], replies)
        reopened = await SQLiteJournal(self.path).load(state.root_ref)
        self.assertEqual(reopened, result)
        job = reopened.job(state.root_ref)
        self.assertIs(job.status, JobStatus.COMPLETED)
        self.assertEqual([m.content_text for m in job.messages if m.tool_ref == "read"], replies)
        with closing(sqlite3.connect(self.path)) as db:
            starts = db.execute("SELECT payload_json FROM dawnray_events WHERE kind='model_started' ORDER BY version")
            payloads = [row[0] for row in starts]
        self.assertEqual(payloads[:2], [request_payload(request) for request in model.requests[:2]])
        self.assertEqual(payloads[2:], ["{}"] * (len(replies) - 1))
        target = NativeTarget(root_ref=state.root_ref, job_ref=state.root_ref)
        history = await self.history(target=target, limit=1000)
        self.assertFalse(history.has_gap)
        self.assertNotIn(observation.content_text, repr(history))
        self.assertEqual([(e.kind, e.call_ref) for e in history.events],
                         [(kind, ref) for ref in refs for kind in ("tool_started", "tool_completed")])

    async def test_history_is_bounded_by_first_read_and_marks_real_gaps(self):
        await self.pending(block=True)
        page = await self.history(limit=1)
        self.assertEqual(page.through, 2)
        self.assertIsNone(page.events[0].call_ref)
        self.assertNotIn("secret-key", repr(page))
        await self.execute(reconcile=self.lookup)
        last = await self.history(cursor=page.next_cursor)
        self.assertEqual([e.kind for e in last.events], ["job_blocked"])
        self.assertIsNone(last.next_cursor)
        with self.assertRaisesRegex(ValueError, "cursor"):
            await self.history(cursor=page.next_cursor, target=replace(self.target, scope="other"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM dawnray_events WHERE version=1")
        history = await self.history()
        self.assertTrue(history.has_gap)
        self.assertEqual([e.kind for e in history.events], ["job_blocked", "tool_reconciled"])
        self.assertEqual((await self.history(cursor=page.next_cursor)).through, 2)

    async def test_history_rechecks_authorization_and_rejects_invalid_positions(self):
        await self.pending(block=True)
        cursor = (await self.history(limit=1)).next_cursor
        for invalid in (object(), replace(cursor, after=True), replace(cursor, through=1 << 64),
                        replace(cursor, after=0), replace(cursor, through=cursor.after)):
            with self.assertRaisesRegex(ValueError, "history_cursor_invalid"):
                await self.history(cursor=invalid)
        with self.assertRaises(PermissionError):
            await self.history(cursor=cursor, authorize=AsyncMock(side_effect=[None, False]))

    async def test_history_does_not_hide_damaged_calls_or_invent_a_tool_block(self):
        state = await self.pending(block=True)
        journal = SQLiteJournal(self.path)
        await journal.load(state.root_ref)
        # 如果任务因工具以外的原因阻塞，事件就没有调用编号，也不带工具事件专用的标记。
        await journal.save(state, RuntimeEvent("job_blocked", state.root_ref), expected=state)
        self.assertEqual([e.kind for e in (await self.history()).events], ["tool_started", "job_blocked"])
        for version, value in ((1, None), (1, " "), (1, b"blob"), (1, "other-key"), (2, None)):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE dawnray_events SET call_ref=? WHERE version=?", (value, version))
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                await self.history()
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE dawnray_events SET call_ref=? WHERE version=?", (self.target.key, version))

    async def test_history_checks_registration_against_the_row_and_the_operation(self):
        """虽然不能逐条重算历史摘要，仍可以独立检查每次调用的标识、参数和对应关系。"""
        await self.pending(block=True)
        with closing(sqlite3.connect(self.path)) as db:
            raw, = db.execute("SELECT payload_json FROM dawnray_events WHERE version=1").fetchone()
            for index, changes in (
                    (2, {"call_ref": "other"}), (2, {"tool_ref": "other"}),
                    (2, {"arguments_json": '{"x":true}'}), (1, {"operation_id": "other"}),
                    (1, {"execution_ref": "other", "attempt_ref": "other_1"})):
                with self.subTest(changes=changes):
                    payload = json.loads(raw)
                    payload[index].update(changes)
                    with db:
                        db.execute("UPDATE dawnray_events SET payload_json=? WHERE version=1", (json.dumps(payload),))
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await self.history()

    async def test_pending_write_cannot_have_a_final_receipt_in_history(self):
        """查询单项操作的早期事件时，仍可用当前快照识别伪造的完成或核实记录。"""
        await self.pending(block=True)
        with closing(sqlite3.connect(self.path)) as db:
            for kind in ("tool_completed", "tool_reconciled"):
                with self.subTest(kind=kind):
                    with db:
                        db.execute("UPDATE dawnray_events SET kind=? WHERE version=1", (kind,))
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await self.history(limit=1)

    async def test_receipt_cannot_move_to_an_earlier_attempt(self):
        await self.pending(block=True)
        self.invoke.side_effect = None
        self.invoke.return_value = "confirmed"
        await self.execute(reconcile=AsyncMock(return_value=NotApplied()))
        history = await self.history()
        self.assertEqual([(e.kind, e.attempt.attempts) for e in history.events], [
            ("tool_started", 1), ("job_blocked", 1), ("tool_not_applied", 1),
            ("tool_started", 2), ("tool_completed", 2),
        ])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_events SET kind='tool_completed' WHERE version=1")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await self.history()

    async def test_registration_requires_the_original_arguments_even_when_empty(self):
        self.target = replace(self.target, arguments={})
        await self.pending(block=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            raw, = db.execute("SELECT payload_json FROM dawnray_events WHERE version=1").fetchone()
            payload = json.loads(raw)
            self.assertEqual(payload[2].pop("arguments_json"), "{}")
            db.execute("UPDATE dawnray_events SET payload_json=? WHERE version=1", (json.dumps(payload),))
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await self.history()

    async def test_invalid_job_cannot_disappear_during_history_filtering(self):
        state = await self.pending(block=True)
        with closing(sqlite3.connect(self.path)) as db:
            for job in (state.root_ref.encode(), "", "missing-job"):
                with self.subTest(job=job):
                    with db:
                        db.execute("UPDATE dawnray_events SET job_ref=? WHERE version=1", (job,))
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                        await self.history(limit=1)

    async def test_private_extension_is_not_a_runtime_tool_attempt(self):
        state = await self.pending()
        journal = SQLiteJournal(self.path)
        await journal.load(state.root_ref)
        extension = RuntimeEvent("tool_metrics", state.root_ref, self.target.key, '{"elapsed":1}')
        await journal.save(state, extension, expected=state)
        page = await self.history()
        self.assertEqual([event.kind for event in page.events], ["tool_started"])
        self.assertFalse(page.has_gap)
        self.assertEqual(page.through, 2)
        # 事件名必须是文本。不能把其他类型的值当成尚未识别的扩展事件直接跳过。
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_events SET kind=CAST(kind AS BLOB) WHERE version=1")
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await self.history()

    async def test_old_payload_is_unattributed_and_bad_metadata_is_not_trusted(self):
        state = await self.pending(block=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            raw, = db.execute("SELECT payload_json FROM dawnray_events WHERE version=1").fetchone()
            db.execute("UPDATE dawnray_events SET payload_json=? WHERE version=1",
                       (json.dumps({"execution_ref": "invented"}),))
        self.assertIsNone((await self.history()).events[0].attempt)
        payload = json.loads(raw)
        payload[1]["attempt_ref"] = "invented"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dawnray_events SET payload_json=? WHERE version=1", (json.dumps(payload),))
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await self.history()
        # 过期核实不依赖不完整的历史。
        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            self.assertEqual((await self.inspect()).execution_ref, state.jobs[0].blocked_call.reference)

    async def test_running_and_blocked_at_deadline(self):
        for blocked in (False, True):
            self.path = self.path.with_name(str(blocked))
            state = await self.pending(block=blocked)
            before = self.stored()
            record = state.jobs[0].pending_call
            with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix - 1):
                with self.assertRaisesRegex(ValueError, "operation_not_expired"):
                    await self.inspect()
            with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
                for evidence, status in (("id", "applied"), (NotApplied(), "not_applied"), (None, "unknown")):
                    lookup = AsyncMock(return_value=evidence)
                    seen = await self.inspect(lookup=lookup, expected_attempt_ref=record.attempt_ref)
                    self.assertEqual((seen.status, seen.external_id), (status, "id" if status == "applied" else None))
                    self.assertEqual((seen.attempt_ref, seen.execution_ref, seen.version),
                                     (record.attempt_ref, record.reference, before[0][0][1]))
                    lookup.assert_awaited_once_with(record.reference)
                for bad in ("", "  ", True, 1, ToolResult("saved"), {"approved": True}):
                    with self.assertRaisesRegex(ValueError, "invalid_inspection_evidence"):
                        await self.inspect(lookup=AsyncMock(return_value=bad))
                with self.assertRaisesRegex(ValueError, "unconfirmed_attempt_required"):
                    await self.inspect(expected_attempt_ref="old")
            self.assertEqual(before, self.stored())
        self.lookup.assert_not_called()
        self.assertEqual(self.invoke.await_count, 2)

    async def test_inspection_cannot_grant_a_retry_or_complete_an_expired_operation(self):
        state = await self.pending(block=True)
        before = self.stored()
        with (patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix),
              patch("dawnray_runtime.reconciliation.time", return_value=state.deadline_unix)):
            await self.inspect(lookup=AsyncMock(return_value=NotApplied()))
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await self.execute(reconcile=self.lookup)
        self.lookup.assert_not_called()
        self.invoke.assert_awaited_once()
        self.assertEqual(before, self.stored())

    async def test_no_create_no_ddl_and_no_access_oracle(self):
        with patch("sqlite3.connect") as connect:
            for read in (self.history, self.inspect):
                for value in (False, True, "allow"):
                    with self.assertRaises(PermissionError):
                        await read(authorize=AsyncMock(return_value=value))
            connect.assert_not_called()
        for read in (self.history, self.inspect):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                await read()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
            await self.inspect()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM sqlite_schema").fetchall(), [])
        state = await self.pending()
        sql = []
        original = sqlite3.connect

        def connect(database, **kwargs):
            self.assertTrue(database.endswith("?mode=ro") and kwargs["uri"])
            db = original(database, **kwargs)
            db.set_trace_callback(sql.append)
            return db

        with patch("sqlite3.connect", connect), patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            await self.history()
            await self.inspect()
        self.assertTrue(sql)
        self.assertTrue(all(s.split()[0] in {"SELECT", "ROLLBACK"} for s in sql), sql)

    async def test_conflicts_precede_lookup_and_receipts_remain_protected(self):
        state = await self.pending()
        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            for changed in (dict(tool="other"), dict(arguments={"x": True}), dict(arguments={"x": 1.0})):
                with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                    await self.inspect(target=replace(self.target, **changed))
            with self.assertRaises(LookupError):
                await self.inspect(target=replace(self.target, scope="foreign"))
            with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                await self.inspect(target=NativeTarget(root_ref=state.root_ref, job_ref=state.root_ref))
            await self.execute(reconcile=AsyncMock(return_value="confirmed"))
            with self.assertRaisesRegex(ValueError, "unconfirmed_attempt_required"):
                await self.inspect()
        self.lookup.assert_not_called()
        self.assertEqual(await self.execute(), "confirmed")
        self.invoke.assert_awaited_once()

    async def test_revoke_or_change_while_waiting(self):
        state = await self.pending()
        before = self.stored()
        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            for checks in ([None, False], [None, None, False], [None, None, None, False]):
                lookup = AsyncMock(return_value="secret")
                with self.assertRaises(PermissionError):
                    await self.inspect(authorize=AsyncMock(side_effect=checks), lookup=lookup)
                self.assertEqual(lookup.await_count, int(len(checks) > 2))

            async def change(_):
                self.target.arguments["x"] = True
                return "secret"

            with self.assertRaisesRegex(ValueError, "operation_arguments_changed"):
                await self.inspect(lookup=change)
        self.assertEqual(self.stored(), before)

    async def test_cancelled_lookup_and_invalid_windows_do_not_change_state(self):
        state = await self.pending()
        before = self.stored()
        for timeout in (True, 0, -1, float("nan"), float("inf"), 10**500):
            with self.assertRaisesRegex(ValueError, "inspection_timeout_invalid"):
                await self.inspect(timeout_seconds=timeout)
        for limit in (False, 0, 1.5, 1001):
            with self.assertRaisesRegex(ValueError, "history_limit_invalid"):
                await self.history(limit=limit)
        started = asyncio.Event()

        async def hold(_):
            started.set()
            await asyncio.Future()

        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            task = asyncio.create_task(self.inspect(lookup=hold))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(before, self.stored())

    async def test_callback_return_cannot_override_cancellation(self):
        """即使应用回调捕获取消后正常返回，查询也必须停止，不能再访问服务或返回已经取得的结果。"""
        state = await self.pending()
        before = self.stored()
        for phase in ("authorize", "lookup", "history"):
            with self.subTest(phase=phase), patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
                entered = asyncio.Event()

                async def swallow(*args):
                    if entered.is_set():
                        return None
                    entered.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        return "late-id" if args else None

                if phase == "history":
                    task = asyncio.create_task(self.history(authorize=swallow))
                elif phase == "authorize":
                    task = asyncio.create_task(self.inspect(authorize=swallow))
                else:
                    task = asyncio.create_task(self.inspect(lookup=swallow))
                await asyncio.wait_for(entered.wait(), timeout=2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.lookup.assert_not_called()
        self.assertEqual(self.stored(), before)

    async def test_ready_authorization_cannot_start_a_query_after_cancellation(self):
        """授权刚就绪时入口收到取消。即使授权任务先恢复，也不能开始读取日志或访问服务。"""
        state = await self.pending(block=True)
        before = self.stored()
        for action in ("history", "inspect", "recover"):
            ready, release = asyncio.Event(), asyncio.Event()
            self.lookup.reset_mock()
            checks = 0

            async def authorize():
                nonlocal checks
                checks += 1
                if checks == (1 if action == "history" else 2):
                    ready.set()
                    await release.wait()

            with self.subTest(action=action), patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
                if action == "history":
                    operation = self.history(authorize=authorize)
                elif action == "inspect":
                    operation = self.inspect(authorize=authorize)
                else:
                    operation = self.execute(authorize=authorize, reconcile=self.lookup)
                task = asyncio.create_task(operation)
                await asyncio.wait_for(ready.wait(), timeout=2)
                with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
                    release.set()
                    self.assertTrue(task.cancel("shutdown"))
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await task
                    self.assertEqual(caught.exception.args, ("shutdown",))
                    connect.assert_not_called()
                self.lookup.assert_not_awaited()
                self.assertEqual(self.stored(), before)
                self.invoke.assert_awaited_once()

    async def test_cancelling_a_busy_history_read_stops_the_retry(self):
        """锁刚释放时取消查询，不应为重试再开一个连接。"""
        await self.pending()
        before = self.stored()
        busy, retry = asyncio.Event(), asyncio.Event()

        async def backoff(_):
            busy.set()
            await retry.wait()

        with closing(sqlite3.connect(self.path)) as owner:
            owner.execute("BEGIN EXCLUSIVE")
            with patch("asyncio.sleep", backoff), patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
                task = asyncio.create_task(self.history())
                await asyncio.wait_for(busy.wait(), timeout=2)
                owner.rollback()
                retry.set()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                connect.assert_called_once()
        self.assertEqual(self.stored(), before)

    async def test_query_cancellation_is_independent_of_handled_group_errors(self):
        """只按查询入口收到的取消停止访问。调用方和授权回调都可以处理自己的任务组异常。"""
        state = await self.pending()
        before = self.stored()
        entered = asyncio.Event()

        async def authorize():
            if not entered.is_set():
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return None

        async def query():
            await handle_group_error()
            return await self.inspect(authorize=authorize)

        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            await self.inspect(authorize=handle_group_error)
            self.lookup.assert_awaited_once()
            async with execution_window(5):
                task = asyncio.create_task(query())
                await asyncio.wait_for(entered.wait(), timeout=2)
                task.cancel("stop")
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await task
                self.assertEqual(caught.exception.args, ("stop",))
        self.lookup.assert_awaited_once()
        self.assertEqual(self.stored(), before)

    async def test_wal_reader_does_not_pin_a_snapshot_during_lookup(self):
        with closing(sqlite3.connect(self.path)) as owner:
            self.assertEqual(owner.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            state = await self.pending()

            async def checkpoint(_):
                with owner:
                    owner.execute("CREATE TABLE other(value)")
                self.assertEqual(owner.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
                return "ok"

            with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
                self.assertEqual((await self.inspect(lookup=checkpoint)).external_id, "ok")

    async def test_late_commit_is_visible_only_to_next_reader(self):
        state = await self.pending()
        journal = SQLiteJournal(self.path)
        original = await journal.load(state.root_ref)

        async def advance(_):
            await journal.save(original, RuntimeEvent("observed", state.root_ref), expected=original)
            return "stale"

        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "inspection_stale"):
                await self.inspect(lookup=advance)
            self.assertEqual((await self.inspect()).version, 2)
        self.assertEqual(len(self.stored()[1]), 2)

    async def test_read_or_recheck_detects_corruption(self):
        for when in ("before", "during"):
            self.path = self.path.with_name(when)
            state = await self.pending()

            async def corrupt(*_):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE dawnray_events SET commit_digest=zeroblob(32)")
                return "misleading"

            if when == "before":
                await corrupt()
            lookup = AsyncMock(side_effect=corrupt)
            with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_read_failed"):
                    await self.inspect(lookup=lookup)
            self.assertEqual(lookup.await_count, int(when == "during"))
            self.assertEqual(len(self.stored()[1]), 1)

    async def test_one_budget_for_read_and_lookup(self):
        state = await self.pending()
        before = self.stored()
        with patch("dawnray_runtime.inspection.time", return_value=state.deadline_unix):
            with self.assertRaisesRegex(TimeoutError, "provider"):
                await self.inspect(lookup=AsyncMock(side_effect=TimeoutError("provider")))
            with bind_execution_budget(ExecutionBudget(monotonic() + 0.1)):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "inspection_timeout"):
                    await self.inspect(lookup=lambda _: asyncio.Future())
            with closing(sqlite3.connect(self.path)) as owner:
                owner.execute("BEGIN EXCLUSIVE")
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "inspection_timeout"):
                    await self.inspect(timeout_seconds=0.1)
                owner.rollback()
            self.lookup.assert_not_called()
        self.assertEqual(self.stored(), before)

    async def test_native_call_matches_intent_and_closed_parent_cannot_restart(self):
        """关闭父任务不能撤回子任务已经发出的请求。"""
        initial = snapshot()
        dispatched = asyncio.Event()

        class ParentAndChild(Model):
            async def generate_turn(self, request):
                if request.trace_id != initial.root_ref:
                    return turn(call("same", "read", {"x": 1}))
                if len(request.messages) == 1:
                    return turn(call("same", "agent.delegate", {"goal": "读取", "role": "reader"}))
                await dispatched.wait()
                return await super().generate_turn(request)

        class Pending(Tools):
            async def execute(self, job, request):
                dispatched.set()
                await asyncio.Future()

        model = ParentAndChild(lambda _: turn(answer="done"))
        engine = RuntimeEngine(initial, model=model, tools=Pending(safe=False),
                               journal=SQLiteJournal(self.path), authorization=Authorization())
        closed = await asyncio.wait_for(engine.run(), timeout=5)
        parent, child = closed.jobs
        self.assertEqual((parent.status, child.status), (JobStatus.COMPLETED, JobStatus.BLOCKED))
        record = child.blocked_call
        root = NativeTarget(root_ref=parent.job_ref, job_ref=parent.job_ref)
        delegated = replace(root, job_ref=child.job_ref)
        parent_page = await self.history(target=root)
        child_page = await self.history(target=delegated)
        self.assertFalse(parent_page.has_gap or child_page.has_gap)
        self.assertEqual([e.kind for e in parent_page.events], ["tool_started", "tool_completed"])
        self.assertEqual([e.kind for e in child_page.events], ["tool_started"])
        self.assertEqual(parent_page.events[0].call_ref, child_page.events[0].call_ref)
        self.assertEqual(parent_page.events[0].attempt.execution_ref, child.created_by_call_ref)
        self.assertEqual(child_page.events[0].attempt.execution_ref, record.reference)
        self.assertNotEqual(child.created_by_call_ref, record.reference)
        target = replace(delegated, call=record.call, operation_id=record.operation_id)
        with patch("dawnray_runtime.inspection.time", return_value=closed.deadline_unix):
            for changed in (dict(operation_id="other"), dict(call=call("same", "read", {"x": True}))):
                with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                    await self.inspect(target=replace(target, **changed))
            self.lookup.assert_not_called()
            self.assertEqual((await self.inspect(target=target)).attempt_ref, record.attempt_ref)
        self.lookup.assert_awaited_once_with(record.reference)
        self.assertEqual(await SQLiteJournal(self.path).load(initial.root_ref), closed)
