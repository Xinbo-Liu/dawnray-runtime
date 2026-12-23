"""让工具调用中途失去响应，再从保存的快照核实结果，检查引擎何时可以继续执行。"""

import asyncio
import json
import unittest
from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, patch

from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution import ToolExecutor
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget, execution_window
from dawnray_runtime.local import AllowAllAccess
from dawnray_runtime.reconciliation import NotApplied, reconcile_call
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import JobStatus, ToolResult
from dawnray_runtime.tool_events import read_attempt
from test_execution_recovery import (
    Journal, LogicalClock, Model, Tools, call, engine, handle_group_error, parallel_reads, snapshot, three_generations, turn,
)


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        """让引擎实际停在第一项结果未知的调用上，保留同批尚未执行的后续步骤。"""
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

    async def test_confirmation_keeps_attempt_separate_from_domain_data(self):
        """阻塞事件和事后补录的回执必须指向同一次尝试。业务回执中的同名字段不能覆盖执行标识。"""
        receipt = '{"execution_ref":"domain","attempt_ref":"private","amount":12.1234567890123456789,"rate":1e-400}'
        await self.resolve(ToolResult("verified", record_json=receipt))
        events = [e for e in self.journal.events if e.call_ref == "one"]
        self.assertEqual([e.kind for e in events], ["tool_started", "job_blocked", "tool_reconciled"])
        for event in events:
            attempt = read_attempt(event)
            self.assertEqual((attempt.attempt_ref, attempt.attempts, attempt.absent_through), (self.attempt, 1, 0))
        self.assertEqual(json.loads(events[-1].payload_json, parse_float=str)[2], json.loads(receipt, parse_float=str))

    async def test_invalid_authorization_result_stops_lookup_or_evidence_commit(self):
        """查询服务前和采纳结果前都要检查权限。返回布尔值不代表通过授权，任务仍须等待。"""
        before = self.journal.value
        for results in ([False], [None, False]):
            access = AllowAllAccess()
            access.check = AsyncMock(side_effect=results)
            lookup = AsyncMock(return_value=ToolResult("verified"))
            with self.assertRaises(PermissionError):
                await reconcile_call(before, job_ref=before.root_ref, attempt_ref=self.attempt,
                                     verify=lookup, journal=self.journal, authorization=access)
            self.assertEqual(lookup.await_count, len(results) - 1)
            self.assertEqual(self.journal.value, before)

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
        """分别恢复三种停止状态，确保任务停止后同批剩余调用不会继续执行。"""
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

    async def test_child_settlement_only_needs_capacity_when_execution_resumes(self):
        """即使其他子任务已占满名额，仍可保存让原任务结束的回执。只有继续运行才需要新名额。"""
        before = self.journal.value
        parent = snapshot().jobs[0]
        child = replace(before.jobs[0], job_ref="stopped", parent_ref=parent.job_ref,
                        created_by_call_ref="delegate-1", depth=1)
        other = replace(parent, job_ref="active", parent_ref=parent.job_ref, created_by_call_ref="delegate-2", depth=1)
        full = replace(before, limits=replace(before.limits, active_children=1),
                       jobs=(child, parent, other), delegations=2)

        async def settle(evidence):
            return await reconcile_call(full, job_ref=child.job_ref, attempt_ref=self.attempt,
                                        verify=AsyncMock(return_value=evidence), journal=journal,
                                        authorization=AllowAllAccess())

        for evidence in (NotApplied(), ToolResult("continue")):
            journal = Journal(full)
            with self.assertRaisesRegex(ValueError, "runtime_active_children_exceeded"):
                await settle(evidence)
            self.assertIs(journal.value, full)
            self.assertEqual(journal.events, [])

        for status in (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.BLOCKED):
            with self.subTest(status=status):
                journal = Journal(full)
                result = ToolResult("verified", outcome=status, outcome_json="{}",
                                    reason="review" if status is JobStatus.BLOCKED else None)
                settled = await settle(result)
                self.assertEqual(journal.value, settled)
                self.assertEqual(settled.job(child.job_ref).status, status)
                self.assertEqual(settled.job(child.job_ref).calls[0].result, result)
                self.assertEqual(settled.job(other.job_ref), other)
                self.assertEqual(settled.job(parent.job_ref), parent)
                self.assertEqual(settled.tool_calls, full.tool_calls)
                self.assertEqual([event.kind for event in journal.events], ["tool_reconciled"])

    async def test_recovered_response_context_reaches_final_answer(self):
        """事后核实得到的回答依据也应随回执保存，让模型能像正常取得回执时一样继续作答。"""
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
        """新尝试再次中断时，旧结论已经不足以证明结果。重试仍沿用原执行标识和剩余次数。"""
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
        events = [e for e in self.journal.events if e.kind in {"tool_started", "tool_not_applied"}]
        first, proof, second = [read_attempt(e) for e in events]
        self.assertEqual((first.attempt_ref, proof.attempt_ref, proof.absent_through),
                         (self.attempt, self.attempt, 1))
        self.assertEqual(second.execution_ref, first.execution_ref)
        self.assertNotEqual(second.attempt_ref, first.attempt_ref)
        self.assertEqual((second.attempts, second.absent_through), (2, 1))

    async def test_authoritative_absence_keeps_policy_and_checks_access(self):
        """即使已确认没有写入，重试时仍须重新检查权限。这次确认不能永久放宽原操作的重试策略。"""
        await self.resolve(NotApplied())
        self.tools.definitions = lambda job: ()
        self.journal.interrupt_after = "tool_rejected"
        with self.assertRaises(asyncio.CancelledError):
            await self.run_engine()
        rejected, pending = self.journal.value.jobs[0].calls
        self.assertEqual((rejected.attempt_ref, rejected.absent_through), (self.attempt, 1))
        self.assertTrue(rejected.result.rejected)
        event = self.journal.events[-1]
        info = read_attempt(event)
        self.assertEqual((info.execution_ref, info.attempt_ref, info.rejected), (rejected.reference, None, True))
        self.assertEqual((self.journal.value.tool_calls, pending.state), (2, "pending"))
        await self.run_engine()
        self.assertIn(self.tools.unavailable_result.content_text,
                      [message.content_text for message in self.journal.value.jobs[0].messages])
        self.assertEqual(self.tools.calls, ["one"])

    async def test_expired_during_lookup(self):
        """核实返回时已经到期，不再发起授权或保存核实结果。"""
        before, clock = self.journal.value, LogicalClock()
        clock.now = before.deadline_unix - 30
        access = AllowAllAccess()
        access.check = AsyncMock(return_value=None)

        async def verify(record):
            clock.now = before.deadline_unix
            return NotApplied()

        # 快照原有的三十秒比交付期限长，但查询时系统时间已先越过快照期限。
        with patch("dawnray_runtime.reconciliation.time", clock):
            async with execution_window(10, reason="delivery_timeout"):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await reconcile_call(before, job_ref=before.root_ref, attempt_ref=self.attempt, verify=verify,
                                         journal=self.journal, authorization=access)
        access.check.assert_awaited_once()
        self.assertEqual(self.journal.value, before)

    async def test_expiry_between_authorization_and_commit(self):
        """查询已经完成。写入方接手时原期限已到，不再采纳回执或允许重试。"""
        before, clock = self.journal.value, LogicalClock()

        async def authorize(job):
            if access.check.await_count == 2:
                asyncio.get_running_loop().call_soon(setattr, clock, "now", clock.now + 2)

        for evidence in (ToolResult("verified"), NotApplied(), None):
            access = AllowAllAccess()
            access.check = AsyncMock(side_effect=authorize)
            with self.subTest(evidence=evidence), clock.drive(), bind_execution_budget(ExecutionBudget.after(1)):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await self.resolve(evidence, access)
                self.assertEqual(access.check.await_count, 2)
                self.assertEqual(self.journal.value, before)

    async def test_commit_wait_uses_original_budget_and_reloads_durable_outcome(self):
        """保存回执和记录未生效的结论都受原期限限制。等待超时不能证明事务已经回滚。"""
        before = self.journal.value
        for evidence in (ToolResult("verified"), NotApplied()):
            for committed, cleanup in product((False, True), repeat=2):
                with self.subTest(evidence=evidence, committed=committed, cleanup=cleanup):
                    self.journal = Journal(before)
                    save = self.journal.save
                    started = asyncio.Event()

                    async def stalled(value, event, *, expected):
                        started.set()
                        if committed:
                            await save(value, event, expected=expected)
                        try:
                            await asyncio.Future()
                        finally:
                            if cleanup:
                                await handle_group_error()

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

    async def test_unhandled_child_group_stops_dispatch_only_for_an_interruption(self):
        """子任务还没有发出工具调用。核实失权必须叫停父任务，普通失败仍只结束子任务。"""
        stale = self.journal.value
        confirmed = await self.resolve(ToolResult("verified"))
        journal, attempt = self.journal, self.attempt

        async def verify():
            if not interrupt:
                raise ValueError("local")
            await reconcile_call(stale, job_ref=stale.root_ref, attempt_ref=attempt, journal=journal,
                                 verify=AsyncMock(return_value=ToolResult("late")), authorization=AllowAllAccess())

        async def verify_and_close():
            await checking.wait()
            try:
                await verify()
            finally:
                # 冲突已经传到本次回调。另一项授权到期时，核实任务还在释放资源。
                clock.now += 2
                await release.wait()

        async def authorize():
            async with execution_window():
                checking.set()
                await asyncio.Future()

        async def check():
            await waiting.wait()
            if mode in ("local", "conflict"):
                async with asyncio.TaskGroup() as group:
                    group.create_task(verify())
                return

            def on_completion(_):
                clock.now += 2

            async with execution_window(1, reason="authorization_timeout"):
                if mode == "gather":
                    try:
                        await asyncio.gather(verify_and_close(), authorize())
                    finally:
                        release.set()
                elif mode == "group":
                    async with asyncio.TaskGroup() as group:
                        group.create_task(verify_and_close())
                        group.create_task(authorize())
                elif mode == "cleanup":
                    try:
                        await verify()
                    finally:
                        # 写入冲突已经发生，清理资源时才到期。
                        clock.now += 2
                        await asyncio.Future()
                else:
                    # 核实任务在期限内失败。完成回调跨过期限，冲突仍在等待链中传递。
                    task = asyncio.create_task(verify())
                    task.add_done_callback(on_completion)
                    await asyncio.gather(asyncio.gather(asyncio.gather(task)))

        class Access(AllowAllAccess):
            async def check(self, job):
                if job.parent_ref and job.status is JobStatus.RUNNING and stage == "authorization":
                    await check()
                if job.pending_call and job.pending_call.call.call_ref == "wait" and job.pending_call.attempts:
                    waiting.set()

        class Plan(Model):
            async def generate_turn(self, request):
                if request.trace_id != outer.value.root_ref:
                    await check()
                if len(request.messages) == 1:
                    return self.produce(request)
                if tools.calls:
                    return turn(answer="done")
                child = json.loads(request.messages[-1].content_text)["job_ref"]
                return turn(call("wait", "agent.wait", {"job_ref": child}), call("next", "read"))

        delegate = call("delegate", "agent.delegate", {"goal": "核实", "role": "reader"})
        clock = LogicalClock()
        modes = ("local", "conflict", "cleanup", "handoff", "gather", "group")
        for stage, mode in product(("authorization", "model"), modes):
            interrupt = mode != "local"
            with self.subTest(stage=stage, mode=mode), clock.drive():
                outer, tools, waiting = Journal(snapshot()), Tools(safe=False), asyncio.Event()
                checking, release = asyncio.Event(), asyncio.Event()
                runtime = RuntimeEngine(outer.value, model=Plan(lambda _: turn(delegate)), tools=tools,
                                        journal=outer, authorization=Access())
                if interrupt:
                    expected = ExceptionGroup if mode == "conflict" else RuntimeExecutionInterrupted
                    with self.assertRaises(expected) as caught:
                        await asyncio.wait_for(runtime.run(), timeout=3)
                    failure = caught.exception
                    if isinstance(failure, ExceptionGroup):
                        failure, = failure.exceptions
                    self.assertIsInstance(failure, RuntimeExecutionInterrupted)
                    self.assertEqual(str(failure), "journal_stale_writer")
                    self.assertEqual(tools.calls, [])
                    self.assertTrue(all(job.status is JobStatus.RUNNING for job in outer.value.jobs))
                    self.assertFalse(any(e.call_ref == "next" for e in outer.events))
                else:
                    result = await asyncio.wait_for(runtime.run(), timeout=3)
                    self.assertEqual(tools.calls, ["next"])
                    self.assertIs(result.jobs[1].status, JobStatus.FAILED)
                self.assertTrue(waiting.is_set())
                self.assertEqual(journal.value, confirmed)

    async def test_run_deadline_preserves_a_conflict_during_callback_cleanup(self):
        """引擎直接等待授权时，清理跨过整轮期限也不能把核实冲突改报为普通超时。"""
        stale, journal, attempt = self.journal.value, self.journal, self.attempt
        confirmed = await self.resolve(ToolResult("verified"))
        clock = LogicalClock()

        class Access(AllowAllAccess):
            async def check(self, job):
                try:
                    await reconcile_call(stale, job_ref=stale.root_ref, attempt_ref=attempt, journal=journal,
                                         verify=AsyncMock(return_value=ToolResult("late")), authorization=AllowAllAccess())
                finally:
                    clock.now += 2
                    await asyncio.Future()

        outer = Journal(snapshot())
        runtime = RuntimeEngine(outer.value, model=self.model, journal=outer, tools=self.tools, authorization=Access())
        with clock.drive(), bind_execution_budget(ExecutionBudget.after(1)):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                await asyncio.wait_for(runtime.run(), timeout=3)
        self.assertEqual(journal.value, confirmed)
        self.assertEqual(outer.events, [])

    async def test_overdue_commit_failure_stops_parent_before_notification(self):
        """核实失败后，子任务的清理跨过期限。父任务即使先于定时通知恢复，也不能继续派发。"""
        clock, ready, released = LogicalClock(), asyncio.Event(), asyncio.Event()
        failure = OSError("lost confirmation")

        async def verify():
            await ready.wait()
            async with execution_window(1, reason="authorization_timeout"):
                try:
                    await self.resolve(ToolResult("confirmed"))
                finally:
                    clock.now += 2
                    released.set()
                    await asyncio.Future()

        class Access(AllowAllAccess):
            async def check(self, job):
                if job.parent_ref:
                    await verify()
                elif job.pending_call and job.pending_call.call.call_ref == "parent":
                    ready.set()
                    await released.wait()

        journal, tools = Journal(snapshot()), Tools(safe=False)
        runtime = RuntimeEngine(journal.value, model=parallel_reads(journal.value.root_ref),
                                journal=journal, tools=tools, authorization=Access())
        with clock.drive(), patch.object(self.journal, "save", side_effect=failure):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
                await asyncio.wait_for(runtime.run(), timeout=4)
        self.assertIs(caught.exception.__cause__, failure)
        self.assertTrue(released.is_set())
        self.assertFalse(any(e.call_ref == "parent" for e in journal.events))
        self.assertEqual(tools.calls, [])

    async def test_save_failure_is_visible_before_the_caller_resumes(self):
        """内层保存失败时唤醒已登记的父任务。子任务的授权到期后，父任务必须在发送前停下。"""
        clock = LogicalClock()

        async def save(*args, **kwargs):
            released.set()
            raise failure

        class Access(AllowAllAccess):
            async def check(self, job):
                if job.parent_ref:
                    await registered.wait()
                    async with execution_window(1, reason="authorization_timeout"):
                        if operation == "reconcile":
                            await resolve(ToolResult("verified"))
                        else:
                            await engine(store, Model(lambda _: turn(answer="done")), Tools()).run()
                elif (record := job.pending_call) and record.call.call_ref == "parent" and record.attempts:
                    registered.set()
                    await released.wait()
                    clock.now += 2

        class Service(Tools):
            async def execute(self, job, request):
                await super().execute(job, request)
                await asyncio.Future()

        resolve = self.resolve
        for operation, failure, reason in (
            ("reconcile", OSError("lost ack"), "journal_commit_unknown"),
            ("reconcile", RuntimeExecutionInterrupted("journal_stale_writer"), "journal_stale_writer"),
            ("run", OSError("lost ack"), "journal_commit_unknown"),
            ("run", asyncio.CancelledError("lost ack"), "journal_commit_unknown"),
        ):
            store = self.journal if operation == "reconcile" else Journal(snapshot())
            registered, released = asyncio.Event(), asyncio.Event()
            outer, tools = Journal(snapshot()), Service(safe=False)
            runtime = RuntimeEngine(outer.value, model=parallel_reads(outer.value.root_ref),
                                    journal=outer, tools=tools, authorization=Access())
            with self.subTest(operation=operation, error=failure), clock.drive(), patch.object(store, "save", save):
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                    await asyncio.wait_for(runtime.run(), timeout=4)
                self.assertTrue(released.is_set())
                self.assertEqual(tools.calls, [])
                self.assertEqual([e.kind for e in outer.events if e.call_ref == "parent"], ["tool_started"])

    async def test_nested_worker_expiry_stops_another_branch_before_cleanup_finishes(self):
        """子任务用单项执行器核实另一笔写入。它已失去写入权且到期，父任务不能趁清理时派发。"""
        stale, journal, attempt = self.journal.value, self.journal, self.attempt
        confirmed = await self.resolve(ToolResult("verified"))
        registered, cleaning, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def check_receipt(reference):
            try:
                await reconcile_call(stale, job_ref=stale.root_ref, attempt_ref=attempt, journal=journal,
                                     verify=AsyncMock(return_value=ToolResult("late")), authorization=AllowAllAccess())
            except RuntimeExecutionInterrupted:
                # 等待告警服务时操作到期。释放资源期间，父任务的授权检查恰好通过。
                try:
                    await asyncio.Future()
                finally:
                    cleaning.set()
                    await asyncio.wait_for(released.wait(), timeout=2)

        class Access(AllowAllAccess):
            async def check(self, job):
                if job.parent_ref:
                    await registered.wait()
                    await executor.execute(scope="orders", key="verify", tool="check", arguments={},
                                           invoke=check_receipt)
                elif (record := job.pending_call) and record.call.call_ref == "parent" and record.attempts:
                    registered.set()
                    await cleaning.wait()
                    released.set()

        class Service(Tools):
            async def execute(self, job, request):
                await super().execute(job, request)
                await asyncio.Future()

        outer, tools = Journal(snapshot()), Service(safe=False)
        runtime = RuntimeEngine(outer.value, model=parallel_reads(outer.value.root_ref),
                                journal=outer, tools=tools, authorization=Access())
        with TemporaryDirectory() as directory:
            executor = ToolExecutor(Path(directory) / "checks.db",
                                    configuration=RuntimeConfiguration(timeout_seconds=1))
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                await asyncio.wait_for(runtime.run(), timeout=5)
        self.assertTrue(released.is_set())
        self.assertEqual(tools.calls, [])
        self.assertEqual(journal.value, confirmed)

    async def test_child_lookup_timeout_stops_ready_parent_before_dispatch(self):
        """子任务的授权超时传出时，父任务刚好通过检查。父任务不能抢在完成通知前发出请求。"""
        with TemporaryDirectory() as directory:
            executor = ToolExecutor(Path(directory) / "review.db", delivery_timeout_seconds=0.05)

            async def check_access():
                await executor.execute(scope="orders", key="review", tool="check", arguments={},
                                       authorize=asyncio.Event().wait, invoke=AsyncMock())

            async def grouped():
                async with asyncio.TaskGroup() as group:
                    group.create_task(check_access())

            for stage, check in product(("initial", "model", "tool"), (check_access, grouped)):
                with self.subTest(stage=stage, check=check.__name__):
                    expected = RuntimeBudgetExhausted if check is check_access else ExceptionGroup
                    error = await self.check_child_stop(check, expected, stage)
                    if isinstance(error, ExceptionGroup):
                        error, = error.exceptions
                    self.assertIsInstance(error, RuntimeBudgetExhausted)
                    self.assertEqual(str(error), "authorization_timeout")

    async def test_mixed_interruption_stops_parent_without_wait(self):
        """应用汇总核实失败与另一项查询的取消。父任务不读子任务，也必须在派发前看到中断。"""
        conflict = RuntimeExecutionInterrupted("journal_stale_writer")
        errors = BaseExceptionGroup("lookups", [conflict, asyncio.CancelledError("sibling")])
        error = await self.check_child_stop(AsyncMock(side_effect=errors), BaseExceptionGroup)
        self.assertIs(error, errors)

    async def check_child_stop(self, check_access, expected, stage="initial"):
        """父任务在子任务释放授权资源后就绪。即使补记未派发需要等待磁盘，也不能再发请求。"""
        ready, released = asyncio.Event(), asyncio.Event()

        class Access(AllowAllAccess):
            async def check(self, job):
                pending = job.pending_call
                if job.parent_ref:
                    if stage == "model" and not job.model_inflight:
                        return
                    if stage == "tool" and not (pending and pending.attempts):
                        return
                    await ready.wait()
                    try:
                        await check_access()
                    finally:
                        released.set()
                elif pending and pending.call.call_ref == "parent" and pending.attempts:
                    ready.set()
                    await released.wait()

        initial, tools = snapshot(), Tools(safe=False)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.db"
            runtime = RuntimeEngine(initial, model=parallel_reads(initial.root_ref), journal=SQLiteJournal(path),
                                    tools=tools, authorization=Access())
            with self.assertRaises(expected) as caught:
                await asyncio.wait_for(runtime.run(), timeout=3)
            saved = await SQLiteJournal(path).load(initial.root_ref)
        self.assertEqual(tools.calls, [])
        self.assertTrue(all(job.status is JobStatus.RUNNING for job in saved.jobs))
        child = saved.jobs[1]
        self.assertFalse(child.model_inflight)
        if stage == "tool":
            record = child.pending_call
            self.assertEqual((record.attempts, record.absent_through), (1, 1))
        return caught.exception

    async def test_closed_branch_reconciliation_cannot_replace_a_later_root_error(self):
        """分支关闭时核实结果已经落盘，确认却丢失了。根任务后来的错误仍属于它自己。"""
        tree = three_generations()
        root, parent, leaf = tree.jobs
        blocked = self.journal.value
        resolve = self.resolve

        class LostAck(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if mode == "cancel":
                    raise asyncio.CancelledError("ack")
                saved.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    raise OSError("lost ack")

        class Host(Tools):
            async def execute(self, job, request):
                try:
                    if mode == "group":
                        async with asyncio.TaskGroup() as group:
                            group.create_task(resolve(evidence))
                    else:
                        await resolve(evidence)
                except asyncio.CancelledError as cancelled:
                    # 日志先取消确认。直到父任务关闭分支，回调才带着原取消退出。
                    saved.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        raise cancelled
                finally:
                    released.set()

        class Plan(Model):
            async def generate_turn(self, request):
                if request.trace_id == leaf.job_ref:
                    return self.produce(request)
                if request.trace_id == parent.job_ref:
                    await saved.wait()
                    return turn(answer="结束这个分支")
                await released.wait()
                raise failure

        for mode, evidence, conflict in product(("direct", "group", "cancel"), (ToolResult("verified"), NotApplied()),
                                                (False, True)):
            with self.subTest(mode=mode, evidence=evidence, conflict=conflict):
                self.journal, outer = LostAck(blocked), Journal(tree)
                saved, released = asyncio.Event(), asyncio.Event()
                failure = RuntimeExecutionInterrupted("journal_stale_writer") if conflict else ConnectionError("root")
                plan = Plan(lambda _: turn(call("verify", "read")))
                with self.assertRaises(type(failure)) as caught:
                    await asyncio.wait_for(engine(outer, plan, Host(safe=False)).run(), timeout=3)
                self.assertIs(caught.exception, failure)
                self.assertFalse(getattr(failure, "__notes__", ()))
                self.assertIs(outer.value.job(root.job_ref).status, JobStatus.RUNNING)
                self.assertIs(outer.value.job(leaf.job_ref).status, JobStatus.BLOCKED)
                event, = self.journal.events
                self.assertEqual(read_attempt(event).attempt_ref, self.attempt)
                saved = self.journal.value.jobs[0].calls[0]
                if isinstance(evidence, NotApplied):
                    self.assertEqual((event.kind, saved.absent_through), ("tool_not_applied", saved.attempts))
                else:
                    self.assertEqual((event.kind, saved.result), ("tool_reconciled", evidence))

    async def test_nested_reconciliation_preserves_commit_and_conflict_on_cancellation(self):
        """外层失去写入权时，取消内层等待不能证明核实回执是否已提交。"""
        before = self.journal.value
        for mode, committed, expired in product(("direct", "group"), (False, True), (False, True)):
            for first in ("conflict", "cancel", "worker_exit"):
                with self.subTest(mode=mode, committed=committed, expired=expired, first=first):
                    self.journal = Journal(before)
                    await self.check_interrupted_reconciliation(mode, committed, expired, first)
        # 等待方可能重新构造取消异常。提交归属取决于退出的回调，不依赖异常对象的身份。
        for mode in ("shield", "batch"):
            with self.subTest(mode=mode):
                self.journal = Journal(before)
                await self.check_interrupted_reconciliation(mode, True, False, "worker_exit")

    async def check_interrupted_reconciliation(self, mode, committed, expired, first):
        """两笔保存同时等待。让外层先报告冲突，或等内层停止等待甚至工作任务退出后再报告。"""
        saving, stopped = asyncio.Event(), asyncio.Event()
        confirmation = asyncio.get_running_loop().create_future()
        wall = LogicalClock()
        save = self.journal.save
        pending = []

        async def delayed(value, event, *, expected):
            if committed:
                await save(value, event, expected=expected)
            else:
                pending.append((value, event, expected))
            saving.set()
            try:
                await confirmation
            finally:
                stopped.set()

        class Conflict(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "tool_completed" and event.call_ref == "child":
                    if expired:
                        wall.now = value.deadline_unix
                    if first != "conflict":
                        confirmation.cancel()
                        await stopped.wait()
                    if first == "worker_exit":
                        # 等引擎回收工作任务，日志才告知原本已发生的写入冲突。
                        try:
                            await asyncio.Future()
                        except asyncio.CancelledError:
                            pass
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)

        resolve = self.resolve

        class Host(Tools):
            async def execute(self, job, request):
                if job.parent_ref:
                    await saving.wait()
                    return ToolResult("done")
                receipt = ToolResult("verified")
                if mode == "group":
                    async with asyncio.TaskGroup() as group:
                        task = group.create_task(resolve(receipt))
                    task.result()
                elif mode == "shield":
                    task = asyncio.create_task(resolve(receipt))
                    try:
                        await asyncio.shield(task)
                    finally:
                        await asyncio.wait((task,))
                elif mode == "batch":
                    result, = await asyncio.gather(resolve(receipt), return_exceptions=True)
                    if isinstance(result, BaseException):
                        raise result
                else:
                    await resolve(receipt)
                raise AssertionError("核实提交尚未确认")

        outer = Conflict(snapshot())
        wall.now = outer.value.deadline_unix - 60
        runtime = RuntimeEngine(outer.value, model=parallel_reads(outer.value.root_ref), tools=Host(safe=False),
                                journal=outer, authorization=AllowAllAccess(), clock=wall)
        with patch.object(self.journal, "save", delayed), self.assertRaisesRegex(
                RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
            await asyncio.wait_for(runtime.run(), timeout=3)
        self.assertIsInstance(caught.exception.__cause__, asyncio.CancelledError)
        self.assertIn("journal_stale_writer", caught.exception.__notes__)
        self.assertEqual(outer.events[-1].kind, "tool_started")
        self.assertEqual(bool(self.journal.events), committed)
        if not committed:
            # 调用方已收到中断，后台事务此时才完成。
            (value, event, expected), = pending
            await save(value, event, expected=expected)
        event, = self.journal.events
        self.assertEqual(event.kind, "tool_reconciled")
        self.assertEqual(read_attempt(event).attempt_ref, self.attempt)
        resumed = Tools(safe=False)
        await engine(self.journal, self.model, resumed).run()
        self.assertEqual(resumed.calls, ["two"])

    async def test_handled_cancelled_save_does_not_taint_a_later_commit(self):
        """应用已接手内层核实的取消，外层随后失权时只报告自己的冲突。"""
        resolve = self.resolve

        class Host(Tools):
            async def execute(self, job, request):
                try:
                    await resolve(ToolResult("verified"))
                except asyncio.CancelledError as error:
                    if error.args != ("verification",):
                        raise
                return ToolResult("handled", outcome=JobStatus.COMPLETED, outcome_json="{}")

        class Conflict(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "tool_completed":
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)

        model = Model(lambda _: turn(call("write", "read")))
        error = asyncio.CancelledError("verification")
        with patch.object(self.journal, "save", side_effect=error):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer") as caught:
                await engine(Conflict(snapshot()), model, Host(safe=False)).run()
        self.assertFalse(getattr(caught.exception, "__notes__", ()))
        self.assertIsNotNone(self.journal.value.jobs[0].blocked_call)

    async def test_storage_timeout_is_distinct_from_expiring_during_commit(self):
        """存储自行报告的异常仍表示提交结果未知。"""
        with patch.object(self.journal, "save", side_effect=TimeoutError("storage")):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                await self.resolve(ToolResult("verified"))
        self.assertEqual(self.journal.value.jobs[0].reason, "tool_result_unknown")

    async def test_old_snapshot_cannot_overwrite_new_attempt(self):
        """如果日志已经有了新进度，旧快照和旧结论即使彼此匹配，也不能覆盖新的提交。"""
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
        """若查询途中权限被撤销，或查到的是拒绝回执，就不能把未知结果改成已完成。"""
        for evidence in (None, NotApplied(), ToolResult("saved")):
            access = AllowAllAccess()
            access.check = AsyncMock(side_effect=[None, PermissionError()])
            with self.assertRaises(PermissionError):
                await self.resolve(evidence, access)
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_evidence"):
            await self.resolve(ToolResult("", rejected=True))
        self.assertEqual(self.journal.value.jobs[0].status, JobStatus.BLOCKED)
