"""通过引擎中断、快照往返和重新派发验证核实边界。"""

import asyncio
import unittest
from dataclasses import replace
from time import monotonic
from unittest.mock import AsyncMock, patch

from dawnray_runtime import RuntimeEngine
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget
from dawnray_runtime.local import AllowAllAccess
from dawnray_runtime.reconciliation import NotApplied, reconcile_call
from dawnray_runtime.state import JobStatus, ToolResult
from test_execution_recovery import Journal, Model, Tools, call, engine, snapshot, turn


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        """先产生一条真实的未确认记录，后续工具尚未派发。"""
        self.journal = Journal(snapshot())
        self.model = Model(lambda request: turn(answer="done") if request.messages[-1].role == "tool"
                           else turn(call("one", "read"), call("two", "read")))
        self.tools = Tools(safe=False, interrupt="one")
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        blocked = await self.run_engine()
        self.attempt = blocked.jobs[0].calls[0].attempt_ref
        self.assertEqual(blocked.jobs[0].reason, "tool_result_unknown")

    async def run_engine(self):
        return await engine(self.journal, self.model, self.tools).run()

    async def resolve(self, evidence, authorization=None):
        return await reconcile_call(
            self.journal.value, job_ref=self.journal.value.root_ref, attempt_ref=self.attempt,
            verify=AsyncMock(return_value=evidence), journal=self.journal,
            authorization=authorization or AllowAllAccess(),
        )

    async def test_model_plan_cannot_turn_into_a_host_operation(self):
        """工具回执已提交但确认丢失时，恢复仍需要原模型生成最终答复。"""
        journal = Journal(snapshot(), interrupt_after="tool_completed")
        model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="done"))
        tools = Tools(safe=False)
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, tools).run()
        saved = journal.value
        self.assertEqual(saved.model_calls, 1)
        with self.assertRaisesRegex(ValueError, "tool_plan_required"):
            RuntimeEngine(saved, model=None, tools=tools, journal=journal, authorization=AllowAllAccess())
        with self.assertRaisesRegex(ValueError, "single_host_operation_required"):
            replace(saved, host_operation=True)
        self.assertIs(journal.value, saved)
        result = await engine(journal, model, tools).run()
        self.assertEqual(result.model_calls, 2)
        self.assertIn("done", result.jobs[0].outcome_json)
        self.assertEqual(tools.calls, ["one"])

    async def test_terminal_receipt_preserves_the_stop_and_outcome(self):
        """逐个恢复三类终态，下一项调用不能越过已结束的任务。"""
        before = self.journal.value
        for status in (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.BLOCKED):
            with self.subTest(status=status):
                self.journal = Journal(before)
                result = ToolResult("saved", outcome=status, outcome_json='{"id":7}',
                                    reason="review_required" if status is JobStatus.BLOCKED else None)
                await self.resolve(result)
                saved = self.journal.value
                self.assertEqual(saved.jobs[0].calls[0].result, result)
                job = (await self.run_engine()).jobs[0]
                self.assertEqual((job.status, job.reason, job.outcome_json),
                                 (status, result.reason, result.outcome_json))
                self.assertEqual(self.tools.calls, ["one"])
                self.assertEqual(saved.tool_calls, 1)
                self.assertEqual(len(self.journal.events), 1)

    async def test_recovered_response_context_reaches_final_answer(self):
        """宿主核实的答复依据应与正常回执一样保存并用于后续回答。"""
        self.journal = Journal(snapshot())
        self.model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="done"))
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        blocked = await self.run_engine()
        self.attempt = blocked.jobs[0].calls[0].attempt_ref
        result = ToolResult("verified", response_context_json='{"frozen":true}')
        await self.resolve(result)
        self.assertEqual(self.journal.value.jobs[0].response_context_json, result.response_context_json)
        self.assertEqual((await self.run_engine()).jobs[0].status, JobStatus.COMPLETED)
        self.assertEqual(self.journal.value.tool_calls, 1)

    async def test_unknown_then_confirmed(self):
        """不确定时保持阻塞，确认后只继续执行第二项。"""
        before = self.journal.value
        self.assertIs(await self.resolve(None), before)
        self.assertIs(self.journal.value, before)
        await self.resolve(ToolResult("receipt"))
        self.assertEqual(self.journal.value.jobs[0].calls[0].result.content_text, "receipt")
        self.assertEqual((await self.run_engine()).jobs[0].status, JobStatus.COMPLETED)
        self.assertEqual(self.tools.calls, ["one", "two"])

    async def test_absence_permits_only_one_attempt(self):
        """新尝试再次中断时不能沿用旧证据，预算和执行标识保持连续。"""
        await self.resolve(NotApplied())
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        root = (await self.run_engine()).jobs[0]
        self.assertEqual(root.reason, "tool_result_unknown")
        self.assertEqual(root.calls[0].reference + "_1", self.attempt)
        self.assertEqual(self.journal.value.tool_calls, 2)
        with self.assertRaisesRegex(ValueError, "unconfirmed_attempt_required"):
            await self.resolve(NotApplied())
        self.assertEqual(self.tools.calls, ["one", "one"])

    async def test_authoritative_absence_keeps_policy_and_checks_access(self):
        """确认未生效仍需核对当前操作权限，不能把策略永久升级为自动重试。"""
        await self.resolve(NotApplied())
        self.tools.definitions = lambda job: ()
        self.journal.interrupt_after = "tool_rejected"
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        rejected, pending = self.journal.value.jobs[0].calls
        self.assertEqual((rejected.attempt_ref, rejected.absent_through), (self.attempt, 1))
        self.assertTrue(rejected.result.rejected)
        self.assertEqual((self.journal.value.tool_calls, pending.state), (2, "pending"))
        await self.run_engine()
        self.assertIn(self.tools.unavailable_result.content_text,
                      [message.content_text for message in self.journal.value.jobs[0].messages])
        self.assertEqual(self.tools.calls, ["one"])

    async def test_expired_during_lookup(self):
        """核实返回时已经超时，旧快照必须保持阻塞。"""
        deadline = self.journal.value.deadline_unix
        with patch("dawnray_runtime.reconciliation.time", side_effect=[deadline - 1, deadline - 1, deadline]):
            with self.assertRaises(RuntimeBudgetExhausted):
                await self.resolve(NotApplied())
        self.assertEqual(self.journal.value.jobs[0].status, JobStatus.BLOCKED)

    async def test_commit_wait_uses_original_budget_and_reloads_durable_outcome(self):
        """核实回执和未执行证明共用原预算。等待超时不能推断提交已回滚。"""
        before = self.journal.value
        for evidence in (ToolResult("verified"), NotApplied()):
            for committed in (False, True):
                with self.subTest(evidence=evidence, committed=committed):
                    self.journal = Journal(before)
                    save = self.journal.save
                    started = asyncio.Event()

                    async def stalled(value, event, *, expected):
                        started.set()
                        if committed:
                            await save(value, event, expected=expected)
                        await asyncio.Future()

                    with patch.object(self.journal, "save", stalled):
                        async with asyncio.timeout(5):
                            with bind_execution_budget(ExecutionBudget(monotonic() + 0.1)):
                                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                                    await self.resolve(evidence)
                    self.assertTrue(started.is_set())
                    saved = self.journal.value.jobs[0]
                    self.assertEqual(self.tools.calls, ["one"])
                    if committed:
                        self.assertIs(saved.status, JobStatus.RUNNING)
                        self.assertFalse(saved.calls[0].unresolved)
                        self.assertEqual(saved.calls[0].result, evidence if isinstance(evidence, ToolResult) else None)
                    else:
                        self.assertEqual(self.journal.value, before)

    async def test_storage_timeout_is_distinct_from_expiring_during_commit(self):
        """存储自行报告的异常仍表示提交结果未知。"""
        with patch.object(self.journal, "save", side_effect=TimeoutError("storage")):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                await self.resolve(ToolResult("verified"))
        self.assertEqual(self.journal.value.jobs[0].reason, "tool_result_unknown")

    async def test_old_snapshot_cannot_overwrite_new_attempt(self):
        """日志实例已推进时，旧的快照与旧证明即使彼此一致也不能生效。"""
        old = self.journal.value
        await self.resolve(NotApplied())
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        await self.run_engine()
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
            await reconcile_call(old, job_ref=old.root_ref, attempt_ref=self.attempt,
                                 verify=AsyncMock(return_value=NotApplied()),
                                 journal=self.journal, authorization=AllowAllAccess())
        self.assertEqual(self.journal.value.tool_calls, 2)

    async def test_revocation_and_invalid_receipt(self):
        """核实期间撤权或拒绝回执不能将未知结果标记为完成。"""
        for evidence in (None, NotApplied(), ToolResult("saved")):
            access = AllowAllAccess()
            access.check = AsyncMock(side_effect=[None, PermissionError()])
            with self.assertRaises(PermissionError):
                await self.resolve(evidence, access)
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_evidence"):
            await self.resolve(ToolResult("", rejected=True))
        self.assertEqual(self.journal.value.jobs[0].status, JobStatus.BLOCKED)
