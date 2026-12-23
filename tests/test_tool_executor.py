"""从实际保存的回执和尝试记录，判断操作重试、权限变化及事后核实是否影响了恢复结果。"""

import asyncio
import sqlite3
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, Mock, patch

from dawnray_runtime import RuntimeConfiguration
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget, execution_window
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import read_tool_history
from dawnray_runtime.state import JobStatus, ToolResult
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown


class ToolExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "calls.db"
        self.invoke = AsyncMock(return_value="comment 7")
        self.operation = dict(scope="tenant", key="post:7", tool="review",
                              arguments={"action": "post", "body": ["ok"]}, invoke=self.invoke)

    async def execute(self, **options):
        return await ToolExecutor(self.path).execute(**(self.operation | options))

    @contextmanager
    def deny_after_registration(self, error):
        """在登记事务提交后撤销权限。以实际提交为准，避免根据授权回调次数猜测请求是否发出。"""
        original = SQLiteJournal.save
        authorize = AsyncMock(return_value=None)

        async def save(journal, state, event, *, expected):
            await original(journal, state, event, expected=expected)
            if event.kind == "tool_started":
                authorize.side_effect = error

        with patch.object(SQLiteJournal, "save", save):
            yield authorize

    async def test_cached_receipt_requires_same_intent_and_current_authority(self):
        self.assertEqual(await self.execute(), "comment 7")
        self.assertEqual(await self.execute(arguments={"body": ["ok"], "action": "post"}), "comment 7")
        for changed in (dict(tool="other"), dict(arguments={"action": "post", "body": ["new"]})):
            with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                await self.execute(**changed)
        with self.assertRaises(PermissionError):
            await self.execute(authorize=AsyncMock(side_effect=PermissionError()))
        self.invoke.assert_awaited_once()
        await self.execute(scope="another")
        self.assertEqual(self.invoke.await_count, 2)
        self.assertNotEqual(*self.invoke.await_args_list)

    async def test_read_requires_permission_before_opening_or_comparing_intent(self):
        """直接调用执行器也不能靠参数冲突探测业务记录。"""
        for invalid in (False, True, "denied"):
            with self.subTest(invalid=invalid), self.assertRaises(PermissionError):
                await self.execute(authorize=AsyncMock(return_value=invalid))
        self.assertFalse(self.path.exists())
        self.invoke.assert_not_awaited()
        await self.execute()
        deny = AsyncMock(side_effect=PermissionError("denied"))
        with self.assertRaisesRegex(PermissionError, "denied"):
            await self.execute(arguments={"action": "other"}, authorize=deny)
        deny.assert_awaited_once()
        with self.assertRaises(PermissionError):
            await self.execute(authorize=AsyncMock(side_effect=[None, False]))
        self.invoke.assert_awaited_once()

    async def test_input_mutation_after_planning_cannot_dispatch_or_return_a_receipt(self):
        for phase in ("authorize", "validate", "cached"):
            args = {"items": [1]}
            options = dict(key=phase, arguments=args)
            if phase == "cached":
                await self.execute(**options)
            self.invoke.reset_mock()

            def mutate():
                args["items"][0] = True  # JSON 中的 1 与 true 是不同的操作参数。

            async def access():
                mutate()

            if phase == "validate":
                options["validate"] = mutate
            else:
                options["authorize"] = access
            with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "operation_arguments_changed"):
                await self.execute(**options)
            self.invoke.assert_not_awaited()

    async def test_unknown_then_reconciled(self):
        self.invoke.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.execute()
        ref = self.invoke.await_args.args[0]
        for options in (dict(recovery="safe_retry"), dict(reconcile=AsyncMock(return_value=None))):
            with self.assertRaises(ToolOutcomeUnknown) as blocked:
                await self.execute(**options)
            self.assertEqual(blocked.exception.execution_ref, ref)
        readback = AsyncMock(return_value="external 7")
        self.assertEqual(await self.execute(reconcile=readback), "external 7")
        readback.assert_awaited_once_with(ref)
        self.assertEqual(await self.execute(), "external 7")
        self.invoke.assert_awaited_once()

    async def test_success_survives_a_lost_commit_acknowledgement(self):
        """操作完成后即使丢失提交确认，也应能重新读取已保存的结果，无需再执行工具。"""
        original = SQLiteJournal.save

        async def lose_ack(journal, state, event, *, expected):
            await original(journal, state, event, expected=expected)
            if event.kind in {"tool_completed", "tool_reconciled"}:
                self.assertEqual(state.jobs[0].status.value, "completed")
                raise RuntimeExecutionInterrupted("ack_lost")

        for key in ("first", "lookup"):
            if key == "lookup":
                with self.assertRaises(TimeoutError):
                    await self.execute(key=key, invoke=AsyncMock(side_effect=TimeoutError()))
            with patch.object(SQLiteJournal, "save", lose_ack):
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "ack_lost"):
                    await self.execute(key=key, reconcile=AsyncMock(return_value="comment 7"))
            self.assertEqual(await self.execute(key=key), "comment 7")
        self.invoke.assert_awaited_once()

    async def test_policy_and_absence(self):
        self.invoke.side_effect = [ConnectionError(), "saved", ConnectionError(), "restored"]
        for key, policy, recovery_options in (
            ("a", "safe_retry", dict(recovery="safe_retry")),
            ("b", "block_unknown", dict(reconcile=AsyncMock(return_value=NotApplied()))),
        ):
            with self.assertRaises(ConnectionError):
                await self.execute(key=key, recovery=policy)
            before = self.invoke.await_args
            await self.execute(key=key, **recovery_options)
            self.assertEqual(before, self.invoke.await_args)
        self.assertEqual(self.invoke.await_count, 4)

    async def test_access_denied_before_handler_can_resume_without_provider_evidence(self):
        """只有能确认本次没有进入处理器，才可以直接重新检查权限并准备执行。"""
        class AccessDenied(Exception):
            """应用用自定义异常拒绝访问。"""

        for error in (PermissionError, AccessDenied, RuntimeExecutionInterrupted):
            for phase in ("read", "validated", "registered"):
                key = f"{error.__name__}-{phase}"
                with self.subTest(key=key):
                    self.invoke.reset_mock()
                    denied = error("denied")
                    with self.deny_after_registration(denied) as auth, self.assertRaises(error) as caught:
                        if phase == "read":
                            auth.side_effect = denied

                        def validated():
                            if phase == "validated":
                                auth.side_effect = denied

                        await self.execute(key=key, authorize=auth, validate=validated)
                    self.assertIs(caught.exception, denied)
                    self.invoke.assert_not_called()
                    lookup = AsyncMock(side_effect=AssertionError("未派发，无需外部核实"))
                    self.assertEqual(await self.execute(key=key, reconcile=lookup), "comment 7")
                    self.invoke.assert_awaited_once()
                    lookup.assert_not_called()

    async def test_nested_timeout_before_dispatch_preserves_the_original_key(self):
        """已登记但未派发。审批记录的查询超时不能耗尽当前操作的时间或封死原键。"""
        for policy in ("block_unknown", "safe_retry"):
            with self.subTest(policy=policy):
                self.invoke.reset_mock()
                target = OperationTarget(scope=self.operation["scope"], key=policy, tool=self.operation["tool"],
                                         arguments=self.operation["arguments"])
                root, _ = target.bind()

                async def authorize():
                    state = await SQLiteJournal(self.path).load(root)
                    if state is not None and state.job(root).status is JobStatus.RUNNING:
                        await read_tool_history(self.path, target=target, authorize=asyncio.Event().wait,
                                                timeout_seconds=0.05)

                with self.assertRaisesRegex(RuntimeBudgetExhausted, "inspection_timeout"):
                    await self.execute(key=policy, recovery=policy, authorize=authorize)
                self.invoke.assert_not_awaited()
                previous = await SQLiteJournal(self.path).load(root)
                record = previous.job(root).pending_call
                self.assertEqual((previous.job(root).status, record.attempts, record.absent_through),
                                 (JobStatus.RUNNING, 1, 1))
                lookup = AsyncMock(side_effect=AssertionError("未派发，无需核实"))
                self.assertEqual(await self.execute(key=policy, recovery=policy, reconcile=lookup), "comment 7")
                self.invoke.assert_awaited_once_with(record.reference)
                lookup.assert_not_called()
                saved = await SQLiteJournal(self.path).load(root)
                self.assertEqual((saved.job(root).status, saved.tool_calls), (JobStatus.COMPLETED, 2))

    async def test_worker_authorization_reports_first_timeout_when_fallback_expires(self):
        """工具返回后，授权回调改用备用检查。若整轮到期，仍要报告先超时的查询并保留未确认的尝试。"""
        target = OperationTarget(**{k: v for k, v in self.operation.items() if k != "invoke"})

        async def authorize():
            if self.invoke.await_count:
                try:
                    await read_tool_history(self.path, target=target, authorize=asyncio.Event().wait,
                                            timeout_seconds=0.05)
                except RuntimeBudgetExhausted:
                    await asyncio.Future()

        executor = ToolExecutor(self.path, configuration=RuntimeConfiguration(timeout_seconds=1))
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "inspection_timeout"):
            await executor.execute(**self.operation, authorize=authorize)
        self.invoke.assert_awaited_once()
        root, _ = target.bind()
        saved = await SQLiteJournal(self.path).load(root)
        self.assertEqual(saved.job(root).blocked_call.reference, self.invoke.await_args.args[0])

    async def test_access_check_keeps_inner_deadline_while_another_task_cleans_up(self):
        """授权服务在独立任务中先到期。释放连接跨过外层期限，不能把原因改成授权超时。"""
        inner = ToolExecutor(self.path, configuration=RuntimeConfiguration(timeout_seconds=1))
        outer = ToolExecutor(self.path, delivery_timeout_seconds=1.5)
        released = asyncio.Event()

        async def query(reference):
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(1)
                released.set()

        async def authorize():
            async with asyncio.TaskGroup() as group:
                group.create_task(inner.execute(scope="tenant", key="access", tool="check", arguments={},
                                                invoke=query))

        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await asyncio.wait_for(outer.execute(**self.operation, authorize=authorize), timeout=5)
        self.assertTrue(released.is_set())
        self.invoke.assert_not_awaited()
        root, _ = OperationTarget(scope="tenant", key="access", tool="check", arguments={}).bind()
        saved = await SQLiteJournal(self.path).load(root)
        self.assertIsNotNone(saved.job(root).blocked_call)

    async def test_cancelling_execute_allows_bounded_authorization_cleanup(self):
        """应用先取消，清理跨过授权期限。执行器只通知一次，归还连接后再传出原取消。"""
        entered, cleaned = asyncio.Event(), asyncio.Event()

        async def authorize():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0.25)
                cleaned.set()

        executor = ToolExecutor(self.path, delivery_timeout_seconds=0.15)
        async with asyncio.timeout(3):
            task = asyncio.create_task(executor.execute(**self.operation, authorize=authorize))
            await entered.wait()
            task.cancel("shutdown")
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
        self.assertEqual(caught.exception.args, ("shutdown",))
        self.assertTrue(cleaned.is_set())
        self.assertFalse(self.path.exists())
        self.invoke.assert_not_called()

    async def test_denial_after_entry_or_during_retry_cannot_erase_uncertainty(self):
        self.invoke.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            await self.execute(recovery="safe_retry")
        with self.assertRaises(PermissionError):
            await self.execute(authorize=AsyncMock(side_effect=PermissionError()), recovery="safe_retry")
        with self.deny_after_registration(RuntimeExecutionInterrupted("denied")) as auth:
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "denied"):
                await self.execute(authorize=auth, recovery="safe_retry")
        with self.assertRaises(ToolOutcomeUnknown):
            await self.execute()
        self.invoke.assert_awaited_once()

    async def test_each_new_dispatch_checks_current_input_without_changing_prior_evidence(self):
        """请求未发出、已确认未生效或允许安全重试时，都要重新校验输入。校验失败不能增加尝试次数。"""
        for phase in ("denied", "absent", "safe_retry"):
            with self.subTest(phase=phase):
                policy = "safe_retry" if phase == "safe_retry" else "block_unknown"
                invoke = AsyncMock(side_effect=[TimeoutError(), "ok"] if phase != "denied" else ["ok"])
                validate = Mock()
                options = dict(key=phase, recovery=policy, invoke=invoke, validate=validate)
                if phase == "denied":
                    with self.deny_after_registration(PermissionError()) as auth, self.assertRaises(PermissionError):
                        await self.execute(authorize=auth, **options)
                else:
                    with self.assertRaises(TimeoutError):
                        await self.execute(**options)
                lookup = AsyncMock(return_value=NotApplied())
                validate.side_effect = ValueError("changed input")
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "changed input"):
                        await self.execute(reconcile=lookup, **options)
                self.assertEqual(invoke.await_count, int(phase != "denied"))
                self.assertEqual(lookup.await_count, int(phase == "absent"))
                validate.side_effect = None
                self.assertEqual(await self.execute(**options), "ok")
                validate.side_effect = AssertionError("读取回执无需校验新输入")
                self.assertEqual(await self.execute(**options), "ok")
                self.assertEqual(validate.call_count, 4)
                self.assertEqual(len(set(item.args[0] for item in invoke.await_args_list)), 1)

    async def test_preflight_and_lookup_cannot_replace_the_saved_plan(self):
        def invalid():
            raise ValueError("input rejected")

        with self.assertRaisesRegex(ValueError, "input rejected"):
            await self.execute(validate=invalid)
        self.invoke.assert_not_called()
        self.invoke.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.execute()
        forged = ToolResult("done", outcome=JobStatus.COMPLETED, outcome_json="{}")
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_evidence"):
            await self.execute(validate=invalid, reconcile=AsyncMock(return_value=forged))
        self.assertEqual(await self.execute(validate=invalid, reconcile=AsyncMock(return_value="ok")), "ok")
        self.invoke.assert_awaited_once()

    async def test_late_validation_failure_stops_before_registration(self):
        """校验结束时已到期，报告整轮超时。校验失败的这次请求不占用尝试次数。"""
        def validate():
            clock.return_value = budget.deadline
            raise ValueError("rejected")

        with patch("dawnray_runtime.execution_budget.monotonic", return_value=0) as clock:
            budget = ExecutionBudget.after(30)
            with bind_execution_budget(budget), self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await self.execute(validate=validate)
        self.invoke.assert_not_awaited()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dawnray_events").fetchone()[0], 0)

    async def test_parent_deadline_keeps_safe_retry_subject_to_current_policy(self):
        """上层先到期。新执行器仍须核对当前策略，允许重试时复用原执行标识。"""
        async def late(reference):
            clock.return_value = budget.deadline
            raise ConnectionError("reply lost")

        for recovery in ("safe_retry", "block_unknown"):
            with self.subTest(recovery=recovery):
                first = AsyncMock(side_effect=late)
                with patch("dawnray_runtime.execution_budget.monotonic", return_value=0) as clock:
                    budget = ExecutionBudget.after(30)
                    with bind_execution_budget(budget), self.assertRaises(RuntimeBudgetExhausted) as caught:
                        await self.execute(key=recovery, recovery="safe_retry", invoke=first)
                    self.assertEqual(str(caught.exception), "deadline_exhausted")
                first.assert_awaited_once()
                retry = AsyncMock(return_value="confirmed")
                if recovery == "safe_retry":
                    result = await self.execute(key=recovery, recovery=recovery, invoke=retry)
                    self.assertEqual(result, "confirmed")
                    retry.assert_awaited_once_with(first.await_args.args[0])
                else:
                    with self.assertRaises(ToolOutcomeUnknown) as blocked:
                        await self.execute(key=recovery, recovery=recovery, invoke=retry)
                    self.assertEqual(blocked.exception.execution_ref, first.await_args.args[0])
                    retry.assert_not_awaited()

    async def test_deadline_persists_the_same_attempt_in_the_block_and_event(self):
        """工具等待回执时操作到期。重新打开日志，核对阻塞原因和原尝试标识。"""
        async def hang(reference):
            await asyncio.Future()

        self.invoke.side_effect = hang
        executor = ToolExecutor(self.path, configuration=RuntimeConfiguration(timeout_seconds=1))
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await executor.execute(**self.operation)
        target = OperationTarget(**{k: v for k, v in self.operation.items() if k != "invoke"})
        root, _ = target.bind()
        state = await SQLiteJournal(self.path).load(root)
        record = state.job(root).blocked_call
        self.assertEqual(record.reference, self.invoke.await_args.args[0])
        with closing(sqlite3.connect(self.path)) as db:
            events = db.execute("SELECT kind, call_ref, payload_json FROM dawnray_events ORDER BY version").fetchall()
        self.assertEqual([e[0] for e in events], ["tool_started", "job_blocked"])
        for _, ref, data in events:
            self.assertEqual(ref, record.call.call_ref)
            self.assertIn(record.attempt_ref, data)
        # 操作到期后只能单独查询结果。execute 不应再调用核实回调，也没有回执需要返回。
        lookup = AsyncMock(return_value="late")
        with patch("dawnray_runtime.execution.time", return_value=state.deadline_unix):
            for callback in (None, lookup):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await self.execute(reconcile=callback)
        lookup.assert_not_awaited()
        self.assertEqual(await SQLiteJournal(self.path).load(root), state)
        self.invoke.assert_awaited_once()

    async def test_run_expires_during_cleanup_of_a_tool_timeout(self):
        """工具自己的定时器已经触发，应用仍在等待整轮结果。清理期间到期也应留下阻塞记录。"""
        cleaning = asyncio.Event()

        async def invoke(reference):
            async with asyncio.timeout(0):
                try:
                    await asyncio.Future()
                finally:
                    cleaning.set()
                    await asyncio.Future()

        self.invoke.side_effect = invoke
        with bind_execution_budget(ExecutionBudget.after(0.3)):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await asyncio.wait_for(self.execute(), timeout=3)
        self.assertTrue(cleaning.is_set())
        with closing(sqlite3.connect(self.path)) as db:
            events = db.execute("SELECT kind FROM dawnray_events ORDER BY version").fetchall()
        self.assertEqual(events, [("tool_started",), ("job_blocked",)])
        self.invoke.assert_awaited_once()

    async def test_outer_timer_records_the_nested_write_before_propagating_timeout(self):
        """上层时限和两层执行器共用同一截止时间。两个操作各自保留原尝试，核实不重复写入。"""
        async def write(reference):
            await asyncio.Future()

        async def nested(reference):
            return await self.execute()

        self.invoke.side_effect = write
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            async with execution_window(1):
                await self.execute(key="outer", invoke=nested)
        with closing(sqlite3.connect(self.path)) as db:
            events = db.execute("SELECT root_ref, kind FROM dawnray_events ORDER BY root_ref, version").fetchall()
        self.assertEqual([kind for _, kind in events], ["tool_started", "job_blocked"] * 2)
        self.assertNotEqual(events[0][0], events[-1][0])
        lookup = AsyncMock(return_value="comment 7")
        self.assertEqual(await self.execute(reconcile=lookup), "comment 7")
        lookup.assert_awaited_once_with(self.invoke.await_args.args[0])
        self.invoke.assert_awaited_once()

    async def test_nested_write_in_task_group_remains_reconcilable(self):
        """任务组会转发取消。恢复仍应找到原尝试，不能因等待方式不同而再次派发。"""
        async def write(reference):
            await asyncio.Future()

        async def middle(reference):
            async with asyncio.TaskGroup() as group:
                task = group.create_task(self.execute())
            return task.result()

        async def outer(reference):
            return await self.execute(key="middle", invoke=middle)

        self.invoke.side_effect = write
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            async with execution_window(0.5):
                await self.execute(key="outer", invoke=outer)
        target = OperationTarget(**{k: v for k, v in self.operation.items() if k != "invoke"})
        root, _ = target.bind()
        state = await SQLiteJournal(self.path).load(root)
        self.assertIsNotNone(state.job(root).blocked_call)
        lookup = AsyncMock(return_value="comment 7")
        self.assertEqual(await self.execute(reconcile=lookup), "comment 7")
        lookup.assert_awaited_once_with(self.invoke.await_args.args[0])
        self.invoke.assert_awaited_once()

    async def test_nested_reconciliation_times_out_under_the_original_budget(self):
        """核实回执仍受业务期限约束。等待超时后重读日志，只有未提交的结果需要再次核实。"""
        for committed in (False, True):
            with self.subTest(committed=committed):
                await self.check_nested_reconciliation(committed)

    async def check_nested_reconciliation(self, committed):
        key = f"write-{committed}"
        write = AsyncMock(side_effect=ConnectionError("lost"))
        with self.assertRaises(ConnectionError):
            await self.execute(key=key, invoke=write)
        lookup = AsyncMock(return_value="confirmed")
        original = SQLiteJournal.save

        async def delayed(journal, state, event, *, expected):
            if event.kind != "tool_reconciled":
                return await original(journal, state, event, expected=expected)
            if committed:
                await original(journal, state, event, expected=expected)
            # 在内层等待提交确认时用尽共享时限，避免提前唤醒把中断点移到外层的下一笔提交。
            clock.return_value = budget.deadline
            await asyncio.Future()

        async def recover(reference):
            return await self.execute(key=key, invoke=write, reconcile=lookup)

        with patch.object(SQLiteJournal, "save", delayed), \
                patch("dawnray_runtime.execution_budget.monotonic", return_value=0) as clock:
            budget = ExecutionBudget.after(0.5)
            with bind_execution_budget(budget), self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await asyncio.wait_for(self.execute(key=f"outer-{key}", invoke=recover), timeout=3)
        self.assertEqual(clock.return_value, budget.deadline)
        self.assertEqual(await recover(None), "confirmed")
        self.assertEqual(lookup.await_count, 1 if committed else 2)
        self.assertEqual(lookup.await_args.args, write.await_args.args)
        write.assert_awaited_once()

    async def test_unknown_result_expires_during_the_last_access_check(self):
        """返回结果未知的通知也须检查权限。操作期限和单次授权时限以先到者为准。"""
        self.invoke.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            await self.execute()
        with self.assertRaises(ToolOutcomeUnknown):
            await self.execute()
        root, _ = OperationTarget(**{k: v for k, v in self.operation.items() if k != "invoke"}).bind()
        state = await SQLiteJournal(self.path).load(root)
        for limit, jump, reason in ((10, False, "deadline_exhausted"), (1, False, "delivery_timeout"),
                                    (1, True, "deadline_exhausted")):
            executor = ToolExecutor(self.path, delivery_timeout_seconds=limit)

            async def authorize():
                if access.await_count == 2:
                    if jump:
                        wall.return_value = state.deadline_unix
                    else:
                        clock.return_value = min(5, limit)

            access = AsyncMock(side_effect=authorize)
            with patch("dawnray_runtime.execution.time", return_value=state.deadline_unix - 5) as wall, \
                    patch("dawnray_runtime.execution_budget.monotonic", return_value=0) as clock:
                with self.subTest(limit=limit, jump=jump), self.assertRaisesRegex(RuntimeBudgetExhausted, reason):
                    await executor.execute(**self.operation, authorize=access)
        self.assertEqual(await SQLiteJournal(self.path).load(root), state)
        self.invoke.assert_awaited_once()

    async def test_deadline_during_receipt_save_never_overwrites_the_late_commit(self):
        """让后台线程收到写入请求后暂停，直到引擎退出才提交。新执行者应能读到原回执。"""
        loop = asyncio.get_running_loop()
        release, finished = Event(), asyncio.Event()
        write = SQLiteJournal._write

        def paused(journal, previous, value, event):
            if event.kind != "tool_completed":
                return write(journal, previous, value, event)
            try:
                if not release.wait(5):
                    raise AssertionError("receipt write still waiting")
                return write(journal, previous, value, event)
            finally:
                loop.call_soon_threadsafe(finished.set)

        with patch.object(SQLiteJournal, "_write", paused), bind_execution_budget(ExecutionBudget.after(0.5)):
            try:
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                    await self.execute()
                self.assertFalse(finished.is_set())
            finally:
                release.set()
        await asyncio.wait_for(finished.wait(), timeout=2)
        self.assertEqual(await self.execute(), "comment 7")
        self.invoke.assert_awaited_once()

    async def test_delivery_timeout_does_not_repeat_a_committed_operation(self):
        """返回结果前，即使权限检查一直不结束，等待时间也要有上限。再次读取已有回执时仍需重新授权。"""
        for invalid in (True, 0, -1, float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "delivery_timeout_invalid"):
                ToolExecutor(self.path, delivery_timeout_seconds=invalid)
        executor = ToolExecutor(self.path, configuration=RuntimeConfiguration(timeout_seconds=60),
                                delivery_timeout_seconds=0.05)

        # 按事务实际提交的时点区分两次权限检查，避免根据浮点数表示的剩余时间猜测执行阶段。
        original = SQLiteJournal.save
        committed = asyncio.Event()
        deliveries = []

        async def observe(journal, state, event, *, expected):
            await original(journal, state, event, expected=expected)
            if event.kind == "tool_completed":
                self.assertIs(state.jobs[0].status, JobStatus.COMPLETED)
                committed.set()

        async def delayed():
            if committed.is_set():
                deliveries.append(self.invoke.await_count)
                await asyncio.Future()

        with patch.object(SQLiteJournal, "save", observe):
            async with asyncio.timeout(5):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "delivery_timeout"):
                    await executor.execute(**self.operation, authorize=delayed)
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                    await executor.execute(**self.operation, authorize=delayed)
                # 即使允许读取缓存，返回回执前也要再检查权限，并限制等待时间。
                first = True

                async def hang_on_delivery():
                    nonlocal first
                    if first:
                        first = False
                        return
                    await delayed()

                with self.assertRaisesRegex(RuntimeBudgetExhausted, "delivery_timeout"):
                    await executor.execute(**self.operation, authorize=hang_on_delivery)
        self.assertEqual(deliveries, [1, 1, 1])
        self.assertEqual(await self.execute(), "comment 7")
        self.invoke.assert_awaited_once()

    async def test_new_receipt_expires_during_the_last_access_check(self):
        """最后一次授权期间系统时间跳到截止点。已保存的回执留到下次授权后读取。"""
        for recovered in (False, True):
            key = f"post-{recovered}"
            target = {k: v for k, v in self.operation.items() if k != "invoke"}
            root, _ = OperationTarget(**(target | {"key": key})).bind()
            write = AsyncMock(return_value="ok")
            lookup = AsyncMock(return_value="ok")
            if recovered:
                write.side_effect = ConnectionError()
                with self.assertRaises(ConnectionError):
                    await self.execute(key=key, invoke=write)

            async def authorize():
                state = await SQLiteJournal(self.path).load(root)
                if state is not None and state.job(root).status is JobStatus.COMPLETED:
                    wall.return_value = state.deadline_unix

            with self.subTest(recovered=recovered), patch("dawnray_runtime.execution.time", return_value=0) as wall:
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "delivery_timeout"):
                    await self.execute(key=key, invoke=write, reconcile=lookup, authorize=authorize)
                self.assertEqual(await self.execute(key=key, invoke=write, authorize=authorize), "ok")
                write.assert_awaited_once()
                self.assertEqual(lookup.await_count, int(recovered))

    async def test_expiry_at_delivery_keeps_the_receipt_and_never_reopens_the_write(self):
        with patch("dawnray_runtime.execution.time", return_value=10**12):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "delivery_timeout"):
                await self.execute()
            denied = AsyncMock(side_effect=PermissionError())
            with self.assertRaises(PermissionError):
                await self.execute(authorize=denied)
            self.assertEqual(await self.execute(), "comment 7")
        denied.assert_awaited_once()
        self.invoke.assert_awaited_once()

    async def test_concurrent_redelivery_does_not_start_second_unsafe_write(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow(reference):
            started.set()
            await finish.wait()
            return "saved"

        first = asyncio.create_task(self.execute(invoke=slow))
        try:
            await asyncio.wait_for(started.wait(), 5)
            with self.assertRaises(ToolOutcomeUnknown):
                await self.execute()
            self.invoke.assert_not_called()
        finally:
            finish.set()
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
            await first

    async def test_invalid_key_and_arguments_fail_before_invocation(self):
        for options in ({"key": ""}, {"scope": " "}, {"arguments": {"v": float("nan")}},
                        {"arguments": {"nested": {1: "bad"}}}, {"recovery": "always"}):
            with self.assertRaises(ValueError):
                await self.execute(**options)
        self.invoke.assert_not_called()
