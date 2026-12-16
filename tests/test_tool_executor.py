"""验证业务身份、安全重试、权限和核实对真实持久化结果的影响。"""

import asyncio
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from dawnray_runtime import RuntimeConfiguration
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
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
        """以真实尝试提交为界撤权，避免把授权调用次数当作派发状态。"""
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
        """落盘后丢失提交确认，已完成的业务操作必须能直接交付。"""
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
        """只有本次确实没有进入处理器时才能直接重新准入。"""
        class AccessDenied(Exception):
            """宿主应用自己的拒绝异常。"""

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
        """未派发、已证实未生效和安全重试均需重新校验。重复校验失败不新增尝试。"""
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

    async def test_delivery_timeout_does_not_repeat_a_committed_operation(self):
        """持续挂起的交付核权必须有界，重读已有回执时重新核权。"""
        for invalid in (True, 0, -1, float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "delivery_timeout_invalid"):
                ToolExecutor(self.path, delivery_timeout_seconds=invalid)
        executor = ToolExecutor(self.path, configuration=RuntimeConfiguration(timeout_seconds=60),
                                delivery_timeout_seconds=0.05)

        # 以事务真实提交为界，避免用浮点剩余时间猜测当前处于哪次核权。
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
                # 缓存命中时允许读取，仍须限时检查交付权限。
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
