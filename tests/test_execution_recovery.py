"""验证完整批次落库、结果复用、未知外呼安全及独立委派生命周期。"""

import asyncio
import json
import unittest
from collections.abc import Callable
from dataclasses import asdict, replace
from itertools import product
from time import monotonic
from types import CoroutineType
from typing import Any
from unittest.mock import patch

import dawnray_runtime.engine as engine_module
from dawnray_runtime.catalog import FlatToolCatalog
from dawnray_runtime.configuration import RuntimeConfiguration
from dawnray_runtime.context import ModelRequestContext
from dawnray_runtime.engine import RuntimeBudgetExhausted, RuntimeEngine
from dawnray_runtime.errors import (
    ModelInputTooLarge,
    ModelResponseInvalid,
    ModelUnavailable,
    RuntimeExecutionInterrupted,
)
from dawnray_runtime.execution_budget import ExecutionBudget, bind_execution_budget
from dawnray_runtime.local import AllowAllAccess as Authorization
from dawnray_runtime.local import LocalTools, ScriptedModel
from dawnray_runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelInputCapacity,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    StructuredModelRequest,
    ToolCall,
)
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import (
    CallRecord,
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeLimits,
    RuntimeSnapshot,
    ToolResult,
)
from dawnray_runtime.tool_events import read_attempt
from dawnray_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolCatalogError,
    ToolOperation,
    ToolSpec,
    define_tool,
)


def call(reference: str, tool: str, arguments: dict[str, object] | None = None) -> ToolCall:
    """生成有唯一身份的测试调用。"""
    return ToolCall(call_ref=reference, tool_ref=tool, arguments_json=json.dumps(arguments or {}))


def turn(*calls: ToolCall, answer: str = "") -> ModelTurn:
    """构造原生 assistant 轮次。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer, tool_calls=calls))


def snapshot() -> RuntimeSnapshot:
    """固定原受理截止及共享预算。"""
    return RuntimeConfiguration(timeout_seconds=600).start("task_test", "检索并回答")


def request_payload(request: ModelRequest) -> str:
    """完整登记保留中立请求的字段顺序和原文，未提供宿主观测时省略该字段。"""
    data = asdict(request)
    if request.host_observation is None:
        del data["host_observation"]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class Journal:
    """每次提交序列化再读取，避免测试只证明内存对象能工作。"""

    def __init__(self, value: RuntimeSnapshot, *, interrupt_after: str | None = None) -> None:
        self.value = value
        self.interrupt_after = interrupt_after
        self.events: list[RuntimeEvent] = []

    async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
        if self.value != expected:
            raise RuntimeExecutionInterrupted("journal_stale_writer")
        self.value = loads_snapshot(dumps_snapshot(value))
        self.events.append(event)
        if event.kind == self.interrupt_after:
            self.interrupt_after = None
            raise asyncio.CancelledError


class Model(ScriptedModel):
    """根据真实请求历史返回下一轮，并保存请求以检查续接。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        super().__init__(produce)
        self.requests: list[ModelRequest] = []

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        return await super().generate_turn(request)


class LogicalClock:
    """由测试推进时间，避免等待真实的任务截止。"""

    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Tools(LocalTools):
    """记录本地工具派发，可指定恢复策略和中断位置。"""

    unavailable_result = ToolResult("所选工具当前不可调用。", rejected=True)

    def __init__(self, *extra: ToolSpec, safe: bool = True, interrupt: str | None = None) -> None:
        operation = ToolOperation("execute", recovery="safe_retry" if safe else "block_unknown")
        read = define_tool(tool_ref="read", description="读取", parameters={"type": "object"}, operations=(operation,))
        super().__init__(read, *extra)
        self.interrupt = interrupt
        self.calls: list[str] = []

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """这些恢复场景不生成公开正文，出现正文回调说明阶段约束被破坏。"""
        raise AssertionError("unexpected_answer_content")

    def unavailable_call(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
        return self.unavailable_result

    async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
        self.calls.append(request.call_ref)
        if request.call_ref == self.interrupt:
            raise asyncio.CancelledError
        return ToolResult("结果 " + request.call_ref)


def engine(journal: Journal, model: Model, tools: Tools) -> RuntimeEngine:
    """以耐久副本恢复，使用相同原截止。"""
    return RuntimeEngine(journal.value, model=model, journal=journal, tools=tools, authorization=Authorization())


class SnapshotTests(unittest.TestCase):
    def test_only_bound_operations_can_start_or_succeed(self) -> None:
        """无操作的计划可等待或拒绝，不能成为未决尝试或成功回执。"""
        record = CallRecord(call("bad", "missing"))
        with self.assertRaisesRegex(ValueError, "runtime_call_attempts_invalid"):
            replace(record, execution_ref="call_bad", attempts=1)
        with self.assertRaisesRegex(ValueError, "runtime_call_not_started"):
            replace(record, result=ToolResult("ok"))

    def test_status_requires_enum_before_snapshot_round_trip(self) -> None:
        """构造时即拒绝与枚举同值的字符串，避免内存执行和快照恢复采用不同状态。"""
        with self.assertRaises(ValueError):
            replace(snapshot().jobs[0], status="running")
        with self.assertRaises(ValueError):
            ToolResult("暂停", outcome="blocked", outcome_json="{}")
        with self.assertRaises(ValueError):
            ToolResult("结果", rejected=0)
        with self.assertRaises(ValueError):
            replace(snapshot().jobs[0], model_inflight=1)

    def test_restore_rejects_missing_or_corrupted_execution_state(self) -> None:
        """已用额度和任务状态不能因快照字段异常而被静默重置。"""
        envelope = json.loads(dumps_snapshot(replace(snapshot(), model_calls=1)))
        data = envelope["snapshot"]
        job = data["jobs"][0]
        missing_counter = data.copy()
        del missing_counter["model_calls"]
        for payload in (
            missing_counter,
            {**data, "tool_calls": True},
            {**data, "jobs": [{**job, "model_inflight": 1}]},
            {**data, "jobs": [{**job, "status": "unknown"}]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                loads_snapshot(json.dumps({**envelope, "snapshot": payload}))


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_nonrepeatable_write_does_not_require_a_live_catalog(self) -> None:
        """未知写入本就禁止自动重发，目录暂不可用不能妨碍落库和外部核实。"""
        journal = Journal(snapshot())
        model = Model(lambda request: turn(call("write", "read")))
        tools = Tools(safe=False, interrupt="write")
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, tools).run()
        started = journal.value.jobs[0].calls[0]

        def unavailable(job):
            raise AssertionError("不能重新选择已禁止重试的操作")

        tools.definitions = unavailable
        tools.catalog.get = unavailable
        result = await engine(journal, model, tools).run()
        self.assertEqual((result.jobs[0].status, result.jobs[0].reason), (JobStatus.BLOCKED, "tool_result_unknown"))
        self.assertEqual(result.jobs[0].calls[0], started)
        self.assertEqual(journal.events[-1].kind, "job_blocked")
        self.assertEqual(tools.calls, ["write"])

    async def test_rejection_is_atomic_and_the_next_call_remains_pending(self) -> None:
        """工具缺失、选择器和普通参数错误都在登记尝试前拒绝。恢复后只执行同批下一项。"""
        review = define_tool(
            tool_ref="review", description="检查", selector="action",
            parameters={"type": "object", "required": ["action", "file"], "properties": {
                "action": {"type": "string", "enum": ["read", "post"]}, "file": {"type": "string"}}},
            operations=(ToolOperation("read"), ToolOperation("post")),
        )
        for request in (call("bad", "missing"), call("bad", "review", {"action": "other", "file": "a"}),
                        call("bad", "review", {"action": "post"})):
            with self.subTest(request=request):
                journal = Journal(snapshot(), interrupt_after="tool_rejected")
                tools = Tools(review, safe=False)
                model = Model(lambda r: turn(request, call("next", "read"))
                              if len(r.messages) == 1 else turn(answer="done"))
                with self.assertRaises(asyncio.CancelledError):
                    await engine(journal, model, tools).run()
                rejected, pending = journal.value.jobs[0].calls
                self.assertTrue(rejected.result.rejected)
                self.assertEqual((rejected.execution_ref, rejected.attempts, rejected.unresolved), (None, 0, False))
                event = journal.events[-1]
                info = read_attempt(event)
                self.assertEqual((info.execution_ref, info.attempt_ref, info.attempts, info.rejected),
                                 (None, None, 0, True))
                self.assertEqual((pending.state, journal.value.tool_calls, tools.calls), ("pending", 1, []))
                with self.assertRaisesRegex(ValueError, "runtime_budget_inconsistent"):
                    replace(journal.value, tool_calls=0)
                restored = await engine(journal, model, tools).run()
                self.assertIs(restored.jobs[0].status, JobStatus.COMPLETED)
                self.assertEqual((restored.tool_calls, tools.calls), (2, ["next"]))
                self.assertEqual([e.call_ref for e in journal.events if e.kind == "tool_started"], ["next"])

    async def test_new_tool_cannot_claim_a_previously_unbound_plan(self) -> None:
        """恢复时即使同名工具已经上线，原计划也不能获得新的操作身份。"""
        journal = Journal(snapshot(), interrupt_after="model_completed")
        model = Model(lambda r: turn(call("old", "review")) if len(r.messages) == 1 else turn(answer="done"))
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, Tools()).run()
        added = define_tool(tool_ref="review", description="检查", parameters={"type": "object"},
                            operations=(ToolOperation("execute"),))
        tools = Tools(added)
        completed = await engine(journal, model, tools).run()
        self.assertIs(completed.jobs[0].status, JobStatus.COMPLETED)
        self.assertEqual(tools.calls, [])
        self.assertEqual([e.kind for e in journal.events if e.kind.startswith("tool_")], ["tool_rejected"])

    async def test_rejection_callback_cannot_supply_a_success_receipt(self) -> None:
        """拒绝回调须明确标出拒绝，不能把未执行的操作保存为成功。"""
        journal, tools = Journal(snapshot()), Tools()
        tools.unavailable_result = ToolResult("ok")
        model = Model(lambda r: turn(call("bad", "unknown")))
        with self.assertRaisesRegex(ValueError, "tool_rejection_required"):
            await engine(journal, model, tools).run()
        self.assertEqual((journal.value.tool_calls, tools.calls), (0, []))
        self.assertEqual(journal.value.jobs[0].calls[0].state, "pending")

    async def test_authorization_interruption_before_dispatch_preserves_identity(self) -> None:
        """原生授权端口拒绝时，重读快照可以区分未派发和派发后失去授权。"""
        class Denied(RuntimeExecutionInterrupted):
            """宿主业务授权中断。"""

        class TrackedTools(Tools):
            async def execute(self, job, request):
                self.reference = job.record_for(request).reference
                return await super().execute(job, request)

        for after_entry in (False, True):
            with self.subTest(after_entry=after_entry):
                journal, tools = Journal(snapshot()), TrackedTools(safe=False)
                model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="ok"))

                class Access:
                    async def check(self, job):
                        if job.calls and job.calls[0].unresolved and bool(tools.calls) == after_entry:
                            raise Denied("access_denied")

                with self.assertRaises(Denied):
                    await RuntimeEngine(journal.value, model=model, tools=tools,
                                        journal=journal, authorization=Access()).run()
                saved = journal.value.jobs[0].calls[0]
                self.assertEqual((saved.attempts, saved.unresolved), (1, after_entry))
                self.assertEqual(tools.calls, ["one"] if after_entry else [])
                resumed = await engine(journal, model, tools).run()
                self.assertEqual(tools.calls, ["one"])
                self.assertEqual(tools.reference, saved.reference)
                if after_entry:
                    self.assertEqual(resumed.jobs[0].reason, "tool_result_unknown")
                else:
                    self.assertIs(resumed.jobs[0].status, JobStatus.COMPLETED)
                    self.assertIn("tool_completed", [event.kind for event in journal.events])
                    self.assertEqual(resumed.tool_calls, 2)

    async def test_model_scope_uses_the_job_that_was_just_authorized(self) -> None:
        """登记下一轮时清空旧批次。依赖原批次的授权不能再让工具对模型可见。"""
        class BatchScope(Tools):
            def definitions(self, job):
                return self.specs if job.calls or len(job.messages) == 1 else ()

        journal, tools = Journal(snapshot()), BatchScope()
        model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="done"))
        result = await engine(journal, model, tools).run()
        first, last = model.requests
        self.assertIn("read", {tool.tool_ref for tool in first.tools})
        self.assertNotIn("read", {tool.tool_ref for tool in last.tools})
        self.assertEqual((result.model_calls, tools.calls), (3, ["one"]))

    async def test_model_rechecks_live_registration_before_generation(self) -> None:
        """即使宿主仍授予原范围，已撤销的定义或绑定也不能出现在实际模型请求中。"""
        for change in ("retired", "schema", "binding", "unavailable", "stable"):
            with self.subTest(change=change):
                tools = Tools()

                class ChangingJournal(Journal):
                    async def save(self, value, event, *, expected=None):
                        await super().save(value, event, expected=expected)
                        if event.kind != "model_started" or value.model_calls != 1:
                            return
                        read, = tools.specs
                        if change == "binding":
                            tools.bindings = ()
                        elif change == "retired":
                            read = replace(read, lifecycle="retired")
                        elif change == "schema":
                            read = replace(read, parameters_json='{"type":"object","additionalProperties":false}')
                        specs = [spec for spec in tools.catalog.specs if spec.tool_ref != read.tool_ref]
                        if change != "unavailable":
                            specs.append(replace(read))
                        tools.catalog = FlatToolCatalog(specs)

                journal = ChangingJournal(snapshot())
                model = Model(lambda _: turn(answer="done"))
                runtime = engine(journal, model, tools)
                if change == "unavailable":
                    with self.assertRaises(ToolCatalogError):
                        await runtime.run()
                    self.assertFalse(model.requests)
                    self.assertEqual(journal.value.model_calls, 1)
                else:
                    result = await runtime.run()
                    request, = model.requests
                    self.assertEqual("read" in {tool.tool_ref for tool in request.tools}, change == "stable")
                    self.assertEqual(result.model_calls, 1 if change == "stable" else 2)
                failures = [json.loads(e.payload_json) for e in journal.events if e.kind == "model_failed"]
                self.assertEqual(failures, [] if change == "stable" else [
                    {"dispatched": False, "reason": "model_not_dispatched"}])
                self.assertFalse(journal.value.jobs[0].model_inflight)

    async def test_dispatch_requires_the_registered_contract_and_current_binding(self) -> None:
        """目录或绑定可能在保存尝试期间变化。旧处理器和临时替换的处理器都不能执行。"""
        for change in ("retired", "schema", "identity", "catalog", "removed", "replaced", "duplicate", "stable"):
            with self.subTest(change=change):
                tools, other = Tools(safe=False), Tools(safe=False)

                class LiveCatalog(FlatToolCatalog):
                    def get(self, tool_ref):
                        spec = super().get(tool_ref)
                        if tool_ref == "read" and any(e.kind == "tool_started" for e in journal.events):
                            if change == "retired":
                                return replace(spec, lifecycle="retired")
                            if change == "identity":
                                return replace(spec, tool_ref="different")
                            if change == "schema":
                                params = {"type": "object", "properties": {"repo": {"type": "string"}},
                                          "required": ["repo"]}
                                return replace(spec, parameters_json=json.dumps(params))
                        return spec

                class ChangingJournal(Journal):
                    async def save(self, value, event, *, expected=None):
                        await super().save(value, event, expected=expected)
                        if event.kind != "tool_started":
                            return
                        if change == "catalog":
                            tools.catalog = FlatToolCatalog(
                                replace(spec, lifecycle="retired") if spec.tool_ref == "read" else spec
                                for spec in tools.catalog.specs)
                        elif change == "removed":
                            tools.bindings = ()
                        elif change == "replaced":
                            tools.bindings = other.bindings
                        elif change == "duplicate":
                            tools.bindings += other.bindings
                        elif change == "stable":
                            tools.bindings = tuple(replace(binding) for binding in tools.bindings)

                tools.catalog = LiveCatalog(tools.catalog.specs)
                journal = ChangingJournal(snapshot())
                model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="done"))
                result = await engine(journal, model, tools).run()
                self.assertEqual(tools.calls, ["one"] if change == "stable" else [])
                self.assertEqual(other.calls, [])
                self.assertEqual(result.tool_calls, 1)
                self.assertEqual([e.kind for e in journal.events if e.kind.startswith("tool_")],
                                 ["tool_started", "tool_completed" if change == "stable" else "tool_rejected"])
                start, end = [read_attempt(e) for e in journal.events if e.call_ref == "one"]
                self.assertEqual(start.attempt_ref, end.attempt_ref)
                self.assertEqual(end.rejected, change != "stable")

    async def test_binding_error_after_registration_cannot_create_a_phantom_dispatch(self) -> None:
        """工具登记后读取绑定失败，可按同一执行身份恢复，无须向外部系统核实。"""
        class CatalogDenied(Tools):
            def definitions(self, job):
                if job.calls and job.calls[0].unresolved:
                    raise PermissionError("catalog denied")
                return super().definitions(job)

        journal = Journal(snapshot())
        model = Model(lambda r: turn(call("one", "read")) if len(r.messages) == 1 else turn(answer="ok"))
        denied = CatalogDenied(safe=False)
        with self.assertRaisesRegex(PermissionError, "catalog denied"):
            await engine(journal, model, denied).run()
        self.assertFalse(denied.calls)
        saved = journal.value.jobs[0].calls[0]
        self.assertEqual((saved.attempts, saved.absent_through), (1, 1))
        self.assertEqual(journal.events[-1].kind, "tool_not_dispatched")
        event = journal.events[-1]
        attempt = read_attempt(event)
        self.assertEqual((attempt.attempt_ref, attempt.absent_through), (saved.attempt_ref, 1))
        tools = Tools(safe=False)
        result = await engine(journal, model, tools).run()
        self.assertEqual(tools.calls, ["one"])
        self.assertEqual(result.tool_calls, 2)
        self.assertEqual(result.jobs[0].status, JobStatus.COMPLETED)

    async def test_failed_authorization_cannot_override_a_lost_journal_lease(self) -> None:
        """登记未派发也要重新核对租约，写入失败时沿用最后一次确认的尝试。"""
        class LostLease(Journal):
            async def save(self, value, event, *, expected=None):
                if event.kind == "tool_not_dispatched":
                    raise RuntimeExecutionInterrupted("lease_lost")
                await super().save(value, event, expected=expected)

        class Access:
            async def check(self, job):
                if job.calls and job.calls[0].unresolved:
                    raise RuntimeExecutionInterrupted("authorization_unavailable")

        journal, tools = LostLease(snapshot()), Tools(safe=False)
        model = Model(lambda r: turn(call("one", "read")))
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "lease_lost"):
            await RuntimeEngine(journal.value, model=model, tools=tools,
                                journal=journal, authorization=Access()).run()
        self.assertTrue(journal.value.jobs[0].calls[0].unresolved)
        self.assertEqual((await engine(journal, model, tools).run()).jobs[0].reason, "tool_result_unknown")
        self.assertFalse(tools.calls)

    async def test_structured_turn_keeps_its_contract_after_history_folding(self) -> None:
        """长历史不能重新开放工具。已经折叠的上下文在重启后仍按对象合同交付。"""
        class Structured(Tools):
            def request_context(self, job, definitions):
                return ModelRequestContext(response_schema_json='{"type":"object"}')

        state = replace(snapshot(), limits=RuntimeLimits(input_bytes=8192))
        root = state.jobs[0]
        previous = ModelMessage(role=MessageRole.USER, content_text="x" * 12000)
        root = RuntimeJob(root.job_ref, root.goal, (previous, *root.messages))
        full = replace(state, jobs=(root,))
        journal, tools = Journal(full), Structured()
        model = Model(lambda _: turn(call("first", "read")))
        with self.assertRaises(ModelInputTooLarge):
            await engine(journal, model, tools).run()
        self.assertEqual((journal.events, model.requests, tools.calls), ([], [], []))

        saved = replace(state, jobs=(replace(root, folded_message_indices=(0,)),))
        for response, expected in (
            (turn(call("one", "read")), JobStatus.BLOCKED),
            (turn(answer="plain text"), JobStatus.BLOCKED),
            (turn(answer='{"n":1,"n":2}'), JobStatus.BLOCKED),
            (turn(answer="[]"), JobStatus.BLOCKED),
            (turn(answer='{"n":1}'), JobStatus.COMPLETED),
        ):
            with self.subTest(response=response):
                model = Model(lambda _, reply=response: reply)
                journal = Journal(loads_snapshot(dumps_snapshot(saved)))
                result = await engine(journal, model, tools).run()
                request, = model.requests
                self.assertIsInstance(request, StructuredModelRequest)
                self.assertEqual(journal.events[0].payload_json, request_payload(request))
                self.assertEqual(request.tools, ())
                receipt, = (m for m in request.messages if "stored_message" in m.content_text)
                self.assertNotIn("read_with", json.loads(receipt.content_text))
                self.assertIs(result.jobs[0].status, expected)
                self.assertEqual(tools.calls, [])

    async def test_oversize_schema_never_dispatches_a_plain_request(self) -> None:
        """Schema 自身超出预算时，在登记尝试之前停止。"""
        class Structured(Tools):
            def request_context(self, job, definitions):
                schema = json.dumps({"type": "object", "description": "x" * 3072})
                return ModelRequestContext(response_schema_json=schema)

        journal = Journal(replace(snapshot(), limits=RuntimeLimits(input_bytes=2048)))
        model, tools = Model(lambda _: turn(call("one", "read"))), Structured()
        with self.assertRaises(ModelInputTooLarge):
            await engine(journal, model, tools).run()
        self.assertEqual((journal.events, model.requests, tools.calls), ([], [], []))

    async def test_preflight_compacts_without_charging_or_repeating_tools(self) -> None:
        """容量预检只重试更短的请求。原工具保留一次执行，无法再折叠时返回超限。"""
        class LongResult(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                return ToolResult("x" * 5000)

        class Limited(Model):
            def validate_request(self, request: ModelRequest) -> None:
                if len(request.messages[-1].content_text) >= 5000:
                    raise ModelInputTooLarge("preflight", capacity=ModelInputCapacity(10000, 100, 3000))

        tools = LongResult()
        model = Limited(lambda r: turn(call("a", "read")) if not tools.calls else turn(answer="ok"))
        journal = Journal(snapshot())
        result = await engine(journal, model, tools).run()
        self.assertEqual(result.jobs[0].folded_message_indices, (2,))
        self.assertEqual((tools.calls, result.model_calls, len(model.requests)), (["a"], 2, 2))
        starts = [event.payload_json for event in journal.events if event.kind == "model_started"]
        self.assertEqual(starts, [request_payload(request) for request in model.requests])

        first = snapshot()
        root = replace(first.jobs[0], messages=(ModelMessage(role=MessageRole.USER, content_text="x" * 5000),))
        journal = Journal(replace(first, jobs=(root,)))
        with self.assertRaises(ModelInputTooLarge):
            await engine(journal, model, tools).run()
        self.assertFalse(journal.events)

    async def test_concurrent_model_requests_share_one_log_limit(self) -> None:
        """第一笔提交未确认时，另一任务已预检完毕。两者按实际登记顺序共用一个名额。"""
        base = snapshot()
        child = replace(base.jobs[0], job_ref="child", parent_ref=base.root_ref,
                        created_by_call_ref="delegate", depth=1)
        ready = asyncio.Event()
        prepared = set()

        class ConcurrentModel(Model):
            def validate_request(self, request):
                prepared.add(request.trace_id)
                if len(prepared) == 2:
                    ready.set()

        class PausingJournal(Journal):
            async def save(self, value, event, *, expected=None):
                if not self.events:
                    await ready.wait()
                await super().save(value, event, expected=expected)

        journal = PausingJournal(replace(base, jobs=(*base.jobs, child), delegations=1))
        model = ConcurrentModel(lambda _: turn(answer="完成"))
        runtime = RuntimeEngine(journal.value, model=model, journal=journal, tools=Tools(),
                                authorization=Authorization(), log_first_n_model_requests=1)
        async with asyncio.timeout(5):
            result = await runtime.run()
        first, second = (event for event in journal.events if event.kind == "model_started")
        self.assertEqual({first.job_ref, second.job_ref}, {base.root_ref, child.job_ref})
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(json.loads(first.payload_json)["trace_id"], first.job_ref)
        self.assertEqual(second.payload_json, "{}")

    async def test_correction_consumes_the_next_log_position(self) -> None:
        """修订仍交给模型，日志上限只影响第二次登记的正文。"""
        state = snapshot()
        journal = Journal(replace(state, jobs=(replace(state.jobs[0], response_context_json="{}"),)))

        def respond(request):
            if len(model.requests) == 1:
                raise ModelResponseInvalid("invalid")
            return turn(answer="完成")

        model = Model(respond)
        result = await RuntimeEngine(journal.value, model=model, journal=journal, tools=Tools(),
                                     authorization=Authorization(), log_first_n_model_requests=1).run()
        self.assertIs(result.jobs[0].status, JobStatus.COMPLETED)
        self.assertEqual((len(model.requests), result.model_calls), (2, 2))
        starts = [event.payload_json for event in journal.events if event.kind == "model_started"]
        self.assertEqual(starts, [request_payload(model.requests[0]), "{}"])

    async def test_concurrent_run_cannot_claim_the_same_pending_call(self) -> None:
        """登记派发期间的第二个运行者不能取得同一批次。"""
        class YieldingJournal(Journal):
            async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
                if event.kind == "tool_started":
                    await asyncio.sleep(0)
                await super().save(value, event, expected=expected)

        tools = Tools(safe=False)
        model = Model(lambda request: turn(call("once", "read"))
                      if len(request.messages) == 1 else turn(answer="完成"))
        runtime = engine(YieldingJournal(snapshot()), model, tools)
        first, second = await asyncio.gather(runtime.run(), runtime.run(), return_exceptions=True)
        self.assertEqual(tools.calls, ["once"])
        self.assertIsInstance(first, RuntimeSnapshot)
        self.assertIsInstance(second, RuntimeError)
        self.assertEqual(str(second), "runtime_already_running")

    async def test_model_registration_checks_quota_before_encoding_and_deadline_after(self) -> None:
        """额度耗尽时直接保存阻塞状态。有额度但编码期间到期时不能提交登记。"""
        base = snapshot()
        encode = engine_module._json

        def expire(value):
            clock.now = state.deadline_unix
            return encode(value)

        for used in (0, base.limits.model_calls):
            with self.subTest(used=used), patch.object(engine_module, "_json", expire):
                clock = LogicalClock()
                state = replace(base, model_calls=used, deadline_unix=clock.now + 60)
                journal, model = Journal(state), Model(lambda _: turn(answer="完成"))
                runtime = RuntimeEngine(state, model=model, journal=journal, tools=Tools(),
                                        authorization=Authorization(), clock=clock)
                if used == base.limits.model_calls:
                    result = await runtime.run()
                    self.assertEqual([event.kind for event in journal.events], ["job_blocked"])
                    self.assertEqual(result.jobs[0].reason, "model_calls_exhausted")
                    self.assertEqual(result, journal.value)
                else:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                        await runtime.run()
                    self.assertEqual(journal.events, [])
                    self.assertEqual(runtime.snapshot, state)
                self.assertEqual(runtime.snapshot.model_calls, used)
                self.assertFalse(runtime.snapshot.jobs[0].model_inflight)
                self.assertEqual(model.requests, [])

    async def test_deadline_during_save_prevents_dispatch(self) -> None:
        """开始事件已提交时若截止已过，不再调用对应的适配器。"""
        for stage in ("model_started", "tool_started"):
            with self.subTest(stage=stage):
                await self.check_deadline_during_save(stage)

    async def check_deadline_during_save(self, stage: str) -> None:
        """每个阶段使用独立的日志和时钟，提交指定事件时立即到达截止时间。"""
        journal, tools = Journal(replace(snapshot(), deadline_unix=60)), Tools()
        model = Model(lambda request: turn(call("once", "read")))

        def clock() -> float:
            return journal.value.deadline_unix if any(e.kind == stage for e in journal.events) else 0

        runtime = RuntimeEngine(journal.value, model=model, journal=journal, tools=tools,
                                authorization=Authorization(), clock=clock)
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await runtime.run()
        self.assertEqual(len(model.requests), 0 if stage == "model_started" else 1)
        self.assertEqual(tools.calls, [])

    async def test_revocation_before_dispatch(self) -> None:
        """模型登记后或异步参数校验结束时失权，均不得继续派发。仅撤下工具时返回拒绝回执。"""
        class CheckedCatalog(FlatToolCatalog):
            checked = False

            async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
                issues = await super().argument_issues(tool_ref, arguments_json)
                await asyncio.sleep(0)
                self.checked = True
                return issues

        class Access(Authorization):
            async def check(self, job: RuntimeJob) -> None:
                model_started = any(event.kind == "model_started" for event in journal.events)
                if (stage == "model" and model_started) or (stage == "tool" and catalog.checked):
                    raise RuntimeExecutionInterrupted("not_allowed")

        class VisibleTools(Tools):
            def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
                if (stage == "scope" and catalog.checked) or (stage == "selection" and journal.events):
                    return ()
                return super().definitions(job)

        for stage in ("model", "tool", "scope", "selection"):
            with self.subTest(stage=stage):
                journal, tools = Journal(snapshot()), VisibleTools(safe=False)
                catalog = CheckedCatalog(tools.catalog.specs)
                tools.catalog = catalog
                model = Model(lambda r: turn(call("once", "read")) if len(r.messages) == 1 else turn(answer="完成"))
                runtime = RuntimeEngine(journal.value, model=model, journal=journal, tools=tools,
                                        authorization=Access())
                if stage in {"scope", "selection"}:
                    result = await runtime.run()
                    self.assertIs(result.jobs[0].status, JobStatus.COMPLETED)
                    first, last = model.requests
                    self.assertEqual("read" in {tool.tool_ref for tool in first.tools}, stage == "scope")
                    self.assertNotIn("read", {tool.tool_ref for tool in last.tools})
                    self.assertEqual(last.messages[-1].content_text, tools.unavailable_result.content_text)
                else:
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "not_allowed"):
                        await runtime.run()
                    self.assertEqual(len(model.requests), 0 if stage == "model" else 1)
                self.assertEqual(tools.calls, [])

    async def test_child_interruption_stops_parent_in_argument_validation(self) -> None:
        """参数校验即使在取消后返回成功，也不能让已失权的父任务继续调用工具。"""
        checking = asyncio.Event()
        lost = RuntimeExecutionInterrupted("lease_lost")

        class DelayedCatalog(FlatToolCatalog):
            async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
                if tool_ref == "read":
                    checking.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        return ()
                return await super().argument_issues(tool_ref, arguments_json)

        class Access(Authorization):
            async def check(self, job: RuntimeJob) -> None:
                if job.parent_ref:
                    await checking.wait()
                    raise lost

        tools = Tools(safe=False)
        tools.catalog = DelayedCatalog(tools.catalog.specs)
        journal = Journal(snapshot())
        delegate = call("create", "agent.delegate", {"goal": "核对资料", "role": "reader"})
        runtime = RuntimeEngine(journal.value, model=Model(lambda _: turn(delegate, call("late", "read"))),
                                journal=journal, tools=tools, authorization=Access())
        async with asyncio.timeout(1) as guard:
            with self.assertRaises(RuntimeExecutionInterrupted) as caught:
                await runtime.run()
        self.assertIs(caught.exception, lost)
        self.assertEqual(tools.calls, [])
        self.assertFalse(guard.expired())

    async def test_cancelled_child_save_survives_parent_adapter_translation(self) -> None:
        """父适配器把取消转为传输错误时，宿主仍应收到子任务保存时的原始取消。"""
        waiting = asyncio.Event()

        class Access(Authorization):
            async def check(self, job: RuntimeJob) -> None:
                if job.parent_ref is not None:
                    await waiting.wait()

        class Interrupted(Journal):
            async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
                if event.kind == "model_started" and event.job_ref != value.root_ref:
                    raise asyncio.CancelledError("child_save")
                await super().save(value, event, expected=expected)

        class Parent(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if len(request.messages) == 1:
                    return self.produce(request)
                waiting.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError as error:
                    raise RuntimeError("transport_error") from error
                raise AssertionError("子任务中断后父任务不应继续")

        journal = Interrupted(snapshot())
        model = Parent(lambda _: turn(call("create", "agent.delegate", {"goal": "核对资料", "role": "reader"})))
        runtime = RuntimeEngine(journal.value, model=model, journal=journal, tools=Tools(), authorization=Access())
        async with asyncio.timeout(2):
            with self.assertRaisesRegex(asyncio.CancelledError, "^child_save$"):
                await runtime.run()
        self.assertTrue(waiting.is_set())
        self.assertIs(journal.value.jobs[0].status, JobStatus.RUNNING)

    async def test_unconfirmed_child_save_stops_root_without_rewriting_budget(self) -> None:
        """子任务保存后丢失确认，根任务应停止等待，不能用旧内存写回失败状态。"""
        class LostAck(Journal):
            async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
                await super().save(value, event, expected=expected)
                if event.kind == "model_started" and event.job_ref != value.root_ref:
                    raise OSError("unconfirmed")

        class Parent(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if len(request.messages) == 1:
                    return self.produce(request)
                await asyncio.Future()
                raise AssertionError("子任务存储异常应中断根任务")

        journal = LostAck(snapshot())
        model = Parent(lambda _: turn(call("create", "agent.delegate", {"goal": "核对资料", "role": "reader"})))
        with self.assertRaises(RuntimeExecutionInterrupted):
            await asyncio.wait_for(engine(journal, model, Tools()).run(), timeout=1)
        self.assertEqual(journal.events[-1].kind, "model_started")
        self.assertEqual(journal.value.model_calls, sum(e.kind == "model_started" for e in journal.events))

    async def test_tool_wait_obeys_root_monotonic_budget_without_reclassifying_its_own_timeout(self) -> None:
        """原 UTC 期限尚远时，工具仍受单调预算约束，工具自身超时保留原异常。"""
        for tool_timeout in (False, True):
            with self.subTest(tool_timeout=tool_timeout):
                await self.check_wait_timeout(tool_timeout)

    async def check_wait_timeout(self, tool_timeout: bool) -> None:
        """为每轮等待绑定独立的工具错误，区分适配器超时和共享截止。"""
        failure = TimeoutError("tool_timeout")

        class WaitingTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                if tool_timeout:
                    raise failure
                await asyncio.Event().wait()
                raise AssertionError("工具等待应由原轮截止取消")

        tools = WaitingTools()
        runtime = engine(Journal(snapshot()), Model(lambda request: turn(call("read-once", "read"))), tools)
        with bind_execution_budget(ExecutionBudget(monotonic() + 0.1)):
            expected = TimeoutError if tool_timeout else RuntimeBudgetExhausted
            with self.assertRaises(expected) as caught:
                await asyncio.wait_for(runtime.run(), timeout=1)
        if tool_timeout:
            self.assertIs(caught.exception, failure)
        else:
            self.assertEqual(str(caught.exception), "deadline_exhausted")
        self.assertEqual(tools.calls, ["read-once"])
        self.assertEqual(runtime.snapshot.job(runtime.snapshot.root_ref).calls[0].state, "running")

    async def test_large_batch_can_be_read_from_durable_context_before_answering(self) -> None:
        """多页数据不会卡在同一超限快照，模型按原索引回读准确事实后继续完成。"""
        facts = "本次构建耗时6200毫秒，上次5000毫秒，增加1200毫秒，增幅24%，出处B.log。"
        original = "完整原文。" * 12000 + facts
        journal = Journal(replace(snapshot(), limits=RuntimeLimits(input_bytes=32000)))

        class LargeTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                return ToolResult(original)

        def produce(request: ModelRequest) -> ModelTurn:
            encoded = json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()
            self.assertLessEqual(len(encoded), 32000)
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if not replies:
                self.assertNotIn("agent.read_context", {tool.tool_ref for tool in request.tools})
                return turn(call("large_one", "read"), call("large_two", "read"))
            page = next((message for message in replies if message.tool_ref == "agent.read_context"), None)
            if page is None:
                self.assertIn("agent.read_context", {tool.tool_ref for tool in request.tools})
                index = json.loads(replies[0].content_text)["stored_message"]
                return turn(call("read_exact", "agent.read_context", {
                    "message_index": index, "start": len(original) - len(facts), "limit": 128}))
            self.assertEqual(json.loads(page.content_text)["text"], facts)
            return turn(answer=facts)

        tools = LargeTools()
        result = await RuntimeEngine(journal.value, model=Model(produce), tools=tools, journal=journal,
                                     authorization=Authorization(), log_first_n_model_requests=0).run()
        root = result.job(result.root_ref)
        self.assertIs(root.status, JobStatus.COMPLETED)
        self.assertIsNotNone(root.outcome_json)
        self.assertEqual(json.loads(root.outcome_json)["answer"], facts)
        self.assertEqual(tools.calls, ["large_one", "large_two"])
        self.assertEqual(result.model_calls, 3)
        self.assertEqual(result.tool_calls, 3)
        self.assertEqual(root.messages[2].content_text, root.messages[3].content_text)
        self.assertEqual(root.messages[3].content_text, original)
        starts = [event.payload_json for event in journal.events if event.kind == "model_started"]
        self.assertEqual(starts, ["{}"] * result.model_calls)

    async def test_batch_saved_before_dispatch_and_completed_result_reused(self) -> None:
        """完成项不重发，续接保留执行身份，未派发项首次取得身份，重试仍消耗原账本。"""
        journal = Journal(snapshot())
        model = Model(lambda request: turn(call("one", "read"), call("two", "read"), call("three", "read"))
                      if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                      else turn(answer="完成"))
        first = Tools(interrupt="two")
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, first).run()
        current = journal.value.job("task_test")
        self.assertEqual([record.state for record in current.calls], ["completed", "running", "pending"])
        references = [record.execution_ref for record in current.calls]
        self.assertIsNotNone(references[0])
        self.assertIsNotNone(references[1])
        self.assertNotEqual(references[0], references[1])
        self.assertIsNone(references[2])
        with self.assertRaisesRegex(ValueError, "runtime_call_execution_ref_invalid"):
            _ = current.calls[2].reference
        completed = next(event for event in journal.events if event.kind == "model_completed")
        self.assertEqual(json.loads(completed.payload_json)["message"]["tool_calls"][1]["call_ref"], "two")
        self.assertEqual([event.kind for event in journal.events][:2], ["model_started", "model_completed"])
        payload = json.loads(dumps_snapshot(journal.value))
        records = payload["snapshot"]["jobs"][0]["calls"]
        for owner, key, changed in (
            (records[1], "retry_safe", 1),
            (records[1], "attempts", 0),
            (records[1]["call"], "arguments_json", '{"item":"other"}'),
            (records[0]["result"], "content_text", "不匹配的回执"),
        ):
            with self.subTest(key=key), patch.dict(owner, {key: changed}), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(payload))
        records[1].pop("execution_ref")
        with self.assertRaises(ValueError):
            loads_snapshot(json.dumps(payload))

        case = self

        class ResumedTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                record = job.record_for(request)
                case.assertEqual(job.calls, journal.value.job(job.job_ref).calls)
                if request.call_ref == "two":
                    case.assertEqual(record.execution_ref, references[1])
                    case.assertEqual(record.attempt_ref, str(references[1]) + "_2")
                else:
                    case.assertEqual(request.call_ref, "three")
                    case.assertIsNotNone(record.execution_ref)
                    case.assertEqual(record.attempt_ref, record.execution_ref + "_1")
                return await super().execute(job, request)

        restricted = Tools(safe=False)
        blocked = await engine(Journal(journal.value), model, restricted).run()
        self.assertEqual(blocked.jobs[0].reason, "tool_result_unknown")
        self.assertEqual(restricted.calls, [])

        resumed = ResumedTools()
        result = await engine(journal, model, resumed).run()
        self.assertEqual(resumed.calls, ["two", "three"])
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(result.tool_calls, 4)
        self.assertIs(result.job("task_test").status, JobStatus.COMPLETED)
        replies = [item.tool_call_ref for item in model.requests[-1].messages if item.role is MessageRole.TOOL]
        self.assertEqual(replies, ["one", "two", "three"])

    async def test_finalize_replays_only_when_terminal_save_was_not_committed(self) -> None:
        """终态写入前中断可重复校验。写入后丢失确认只需重读，二者都复用已保存的正文。"""
        class Finalizer(Tools):
            validations = 0

            async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
                self.validations += 1
                return await super().finalize(job, message)

        class LostAck(Journal):
            fail_once = True

            async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
                if event.kind == "job_finished" and self.fail_once:
                    self.fail_once = False
                    if after_write:
                        await super().save(value, event, expected=expected)
                    raise OSError("unconfirmed")
                await super().save(value, event, expected=expected)

        for after_write in (False, True):
            with self.subTest(after_write=after_write):
                journal, tools = LostAck(snapshot()), Finalizer()
                model = Model(lambda _: turn(answer="已保存的正文"))
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                    await engine(journal, model, tools).run()
                for _ in range(2):
                    result = await engine(journal, model, tools).run()
                    self.assertIs(result.jobs[0].status, JobStatus.COMPLETED)
                    self.assertEqual(result.model_calls, 1)
                self.assertEqual(len(model.requests), 1)
                self.assertEqual(tools.validations, 1 if after_write else 2)
                self.assertEqual(sum(e.kind == "job_finished" for e in journal.events), 1)

    async def test_durable_model_body_is_finalized_without_another_model_call(self) -> None:
        """正文已提交而最终采用前退出时，恢复继续校验，已耗尽的调用额度不阻止交付。"""
        journal = Journal(replace(snapshot(), limits=RuntimeLimits(model_calls=1)), interrupt_after="model_completed")
        model = Model(lambda request: turn(answer="已持久化的完整正文。"))
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, Tools()).run()
        self.assertFalse(journal.value.jobs[0].model_inflight)
        self.assertIs(journal.value.jobs[0].status, JobStatus.RUNNING)

        result = await engine(journal, model, Tools()).run()
        root = result.job(result.root_ref)
        self.assertIs(root.status, JobStatus.COMPLETED)
        self.assertEqual(json.loads(root.outcome_json or "{}")["answer"], "已持久化的完整正文。")
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(len(model.requests), 1)

    async def test_prepared_same_turn_body_is_validated_without_a_closing_model_turn(self) -> None:
        """正文与准备收据按原身份恢复，交付完整候选，不额外生成可能丢失正文的收尾。"""
        for interrupt_after in (None, "model_completed", "tool_completed"):
            with self.subTest(interrupt_after=interrupt_after):
                await self.check_prepared_body(interrupt_after)

    async def check_prepared_body(self, interrupt_after: str | None) -> None:
        class PreparingTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                return ToolResult("依据已确认。", response_context_json='{"frozen":true}')

        body = "构建日志显示本次构建耗时6200毫秒，全部测试通过。"
        model = Model(lambda request: turn(call("prepare", "read"), answer=body)
                      if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                      else turn(answer="以上就是完整概述。"))
        journal, tools = Journal(snapshot(), interrupt_after=interrupt_after), PreparingTools()
        if interrupt_after is not None:
            with self.assertRaises(asyncio.CancelledError):
                await engine(journal, model, tools).run()
        result = await engine(journal, model, tools).run()
        root = result.job(result.root_ref)
        self.assertIs(root.status, JobStatus.COMPLETED)
        self.assertEqual(json.loads(root.outcome_json or "{}")["answer"], body)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(tools.calls, ["prepare"])
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(root.messages[-2].content_text, body)

    async def test_invalid_prepared_body_returns_feedback_before_adopting_a_complete_replacement(self) -> None:
        """准备成功不能绕过正文校验，失败候选不交付，修正仍沿原预算重新准备。"""
        finalized: list[str] = []

        class PreparingTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                return ToolResult("依据已确认。", response_context_json='{"frozen":true}')

            async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
                finalized.append(message.content_text)
                if message.content_text == "未经核对的正文。":
                    return ToolResult("正文未交付，请核对并完整重写。")
                return await super().finalize(job, message)

        def produce(request: ModelRequest) -> ModelTurn:
            if not any(message.role is MessageRole.ASSISTANT for message in request.messages):
                return turn(call("first", "read"), answer="未经核对的正文。")
            exchange, feedback = request.messages[-2:]
            self.assertIs(feedback.role, MessageRole.TOOL)
            self.assertEqual(feedback.tool_ref, "answer_feedback")
            self.assertEqual(exchange.tool_calls[0].call_ref, feedback.tool_call_ref)
            self.assertEqual(feedback.content_text, "正文未交付，请核对并完整重写。")
            self.assertTrue(request.tools)
            return turn(call("corrected", "read"), answer="核对后的完整正文。")

        journal, tools, model = Journal(snapshot()), PreparingTools(), Model(produce)
        result = await engine(journal, model, tools).run()
        root = result.job(result.root_ref)
        self.assertIs(root.status, JobStatus.COMPLETED)
        self.assertEqual(json.loads(root.outcome_json or "{}")["answer"], "核对后的完整正文。")
        self.assertEqual(finalized, ["未经核对的正文。", "核对后的完整正文。"])
        self.assertEqual(tools.calls, ["first", "corrected"])
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual([event.kind for event in journal.events].count("answer_feedback"), 1)

    async def test_truncated_body_still_requires_another_complete_turn(self) -> None:
        """截断只重写完整回答，正常与恢复路径均保留已有声明，不交付半答或仅续写尾部。"""
        for restart, prepared in product((False, True), repeat=2):
            with self.subTest(restart=restart, prepared=prepared):
                await self.check_truncated_body(restart, prepared)

    async def check_truncated_body(self, restart: bool, prepared: bool) -> None:
        finalized: list[str] = []

        class RecordingTools(Tools):
            async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
                finalized.append(message.content_text)
                return await super().finalize(job, message)

        initial = snapshot()
        declaration = '{"frozen":true}' if prepared else None
        initial = replace(initial, jobs=(replace(initial.jobs[0], response_context_json=declaration),))
        journal = Journal(replace(initial, limits=RuntimeLimits(model_calls=2)),
                          interrupt_after="model_completed" if restart else None)

        def produce(request: ModelRequest) -> ModelTurn:
            if not any(message.role is MessageRole.ASSISTANT for message in request.messages):
                return replace(turn(answer="尚未生成完整的片段。"), finish_reason="length_limit")
            self.assertIs(request.messages[-1].role, MessageRole.TOOL)
            self.assertEqual(request.messages[-1].tool_ref, "model_incomplete")
            self.assertEqual(request.messages[-1].tool_call_ref, request.messages[-2].tool_calls[0].call_ref)
            self.assertIn("按当前正文生成上下文", request.messages[-1].content_text)
            self.assertIn("不要续写或引用刚才被截断的片段", request.messages[-1].content_text)
            self.assertIsNot(bool(request.tools), prepared)
            return turn(answer="补全后的完整正文。")

        model = Model(produce)
        tools = RecordingTools()
        if restart:
            with self.assertRaises(asyncio.CancelledError):
                await engine(journal, model, tools).run()
        result = await engine(journal, model, tools).run()
        self.assertIs(result.job(result.root_ref).status, JobStatus.COMPLETED)
        self.assertEqual(result.job(result.root_ref).response_context_json, declaration)
        self.assertEqual(finalized, ["补全后的完整正文。"])
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(len(model.requests), 2)

    async def test_truncated_tool_batch_is_not_adopted_or_dispatched_after_recovery(self) -> None:
        """截断批次不能进入执行快照，已派发模型沿原账本暂停，恢复不得补派工具或重发模型。"""
        initial = replace(snapshot(), limits=RuntimeLimits(model_calls=1))
        journal, tools = Journal(initial), Tools()
        model = Model(lambda request: replace(turn(call("one", "read"), call("two", "read")),
                                              finish_reason="length_limit"))

        with self.assertRaisesRegex(ModelUnavailable, "model_result_unknown"):
            await engine(journal, model, tools).run()
        current = journal.value.job(initial.root_ref)
        self.assertTrue(current.model_inflight)
        self.assertFalse(current.calls)
        self.assertEqual(current.messages, initial.jobs[0].messages)
        self.assertEqual([event.kind for event in journal.events], ["model_started", "model_failed"])
        self.assertEqual(json.loads(journal.events[-1].payload_json),
                         {"dispatched": True, "reason": "model_result_unknown"})
        self.assertEqual(tools.calls, [])
        self.assertEqual(journal.value.tool_calls, 0)
        self.assertEqual(journal.value.model_calls, 1)
        self.assertEqual(len(model.requests), 1)

        result = await engine(journal, model, tools).run()
        self.assertIs(result.job(initial.root_ref).status, JobStatus.BLOCKED)
        self.assertEqual(result.job(initial.root_ref).reason, "model_result_unknown")
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.tool_calls, 0)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(len(model.requests), 1)

    async def test_retry_without_dispatch_preserves_the_original_unknown(self) -> None:
        """首次写入已生效，重试未发出时不能用拒绝回执覆盖它，也不能执行同批下一项。"""
        for mode in ("before", "save", "validation", "lookup", "catalog", "binding", "invalid", "budget",
                     "confirmed", "business"):
            with self.subTest(mode=mode):
                await self.check_retry_admission(mode)

    async def check_retry_admission(self, mode: str) -> None:
        revoked = False
        sent: list[tuple[str, str]] = []
        receipts: list[str] = []

        class ChangingJournal(Journal):
            async def save(self, value, event, *, expected=None):
                nonlocal revoked
                await super().save(value, event, expected=expected)
                if mode == "save" and event.kind == "tool_started" and sent:
                    revoked = True
                if mode == "binding" and event.kind == "tool_started" and sent:
                    tools.bindings = ()

        class ChangingCatalog(FlatToolCatalog):
            def get(self, tool_ref):
                # 仅模拟重试已登记、派发前查询目录失败。新引擎装配仍有可读的初始定义。
                if (mode == "lookup" and sent and journal.value.jobs[0].status is JobStatus.RUNNING
                        and journal.value.jobs[0].calls[0].attempts == 2):
                    raise ToolCatalogError(tool_ref, "unavailable", "读取目录失败")
                return super().get(tool_ref)

            async def argument_issues(self, tool_ref, arguments_json):
                nonlocal revoked
                if sent and mode == "catalog":
                    raise ToolCatalogError(tool_ref, "unavailable", "目录暂不可用")
                if sent and mode == "invalid":
                    return (ToolArgumentIssue((), "required", "missing", (), ()),)
                issues = await super().argument_issues(tool_ref, arguments_json)
                if sent and mode == "validation":
                    await asyncio.sleep(0)
                    revoked = True
                return issues

        class Writes(Tools):
            def definitions(self, job):
                return () if revoked else self.specs

            def unavailable_call(self, job, request):
                receipts.append("unavailable")
                return super().unavailable_call(job, request)

            async def execute(self, job, request):
                sent.append((request.call_ref, job.record_for(request).reference))
                if len(sent) == 1:
                    raise ConnectionError("reply lost")
                if mode == "business" and request.call_ref == "write":
                    return ToolResult("已核实未受理", rejected=True)
                return ToolResult("confirmed")

        state = replace(snapshot(), limits=RuntimeLimits(tool_calls=1 if mode == "budget" else 5))
        journal, tools = ChangingJournal(state), Writes()
        tools.catalog = ChangingCatalog(tools.catalog.specs)
        model = Model(lambda r: turn(call("write", "read"), call("next", "read"))
                      if len(r.messages) == 1 else turn(answer="ok"))
        with self.assertRaises(ConnectionError):
            await engine(journal, model, tools).run()
        revoked = mode == "before"
        restored = await engine(journal, model, tools).run()
        root = restored.jobs[0]
        self.assertEqual(receipts, [])
        if mode in ("confirmed", "business"):
            self.assertIs(root.status, JobStatus.COMPLETED)
            if mode == "business":
                self.assertEqual(model.requests[-1].messages[-2].content_text, "已核实未受理")
                # 处理器可返回业务拒绝。准入拒绝不能替更早的未决尝试下结论。
                receipt = next(e for e in journal.events if e.kind == "tool_completed" and e.call_ref == "write")
                self.assertTrue(read_attempt(receipt).rejected)
                with self.assertRaisesRegex(ValueError, "invalid_tool_event"):
                    read_attempt(replace(receipt, kind="tool_rejected"))
            self.assertEqual([item[0] for item in sent], ["write", "write", "next"])
            self.assertEqual(sent[0][1], sent[1][1])
            return
        self.assertEqual((root.status, root.reason), (JobStatus.BLOCKED, "tool_result_unknown"))
        self.assertEqual(len(sent), 1)
        original, pending = root.calls
        self.assertEqual((original.reference, original.result, pending.attempts), (sent[0][1], None, 0))
        self.assertEqual(original.attempts, 2 if mode in ("save", "lookup", "binding") else 1)
        self.assertEqual(sum(e.kind == "tool_started" for e in journal.events), original.attempts)
        self.assertEqual(restored.tool_calls, original.attempts)
        self.assertNotIn("tool_completed", [event.kind for event in journal.events])
        self.assertEqual(journal.events[-1].call_ref, "write")
        event = journal.events[-1]
        info = read_attempt(event)
        self.assertEqual((info.attempt_ref, info.absent_through), (original.attempt_ref, 0))
        if mode == "binding":
            tools = Writes()
        self.assertEqual(await engine(journal, model, tools).run(), restored)

    async def test_child_cancelled_before_first_step_interrupts_parent(self) -> None:
        """子协程还未进入执行循环时也能感知独立取消，已登记的子任务留给恢复流程。"""
        stopped = asyncio.Event()
        original = asyncio.create_task
        journal, tools = Journal(snapshot()), Tools()

        def schedule(operation, *, name):
            worker = original(operation, name=name)
            if name != "agent-task_test":
                worker.cancel("check cancelled in queue")
                worker.add_done_callback(lambda _: stopped.set())
            return worker

        class QueueModel(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if request.messages[-1].role is MessageRole.USER:
                    return turn(call("assign", "agent.delegate", {"goal": "检查", "role": "reader"}))
                await stopped.wait()
                return turn(answer="结束")

        runtime = engine(journal, QueueModel(lambda _: turn(answer="结束")), tools)
        with patch.object(asyncio, "create_task", schedule), self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(runtime.run(), timeout=5)
        self.assertTrue(stopped.is_set())
        self.assertEqual(journal.value.delegations, 1)
        self.assertEqual(journal.value.jobs[1].status, JobStatus.RUNNING)
        self.assertEqual(tools.calls, [])

    async def test_cancelled_child_interrupts_progress_reads_and_waits(self) -> None:
        """子任务自己的等待对象被取消时，进度查询和等待都交回控制权，后续调用留在原计划里。"""
        for query, phase in product(("agent.read", "agent.wait"), ("tool", "model")):
            with self.subTest(query=query, phase=phase):
                await self.check_cancelled_child(query, phase)

    async def check_cancelled_child(self, query: str, phase: str) -> None:
        """只取消子任务正在等待的结果，父任务保持运行，直至引擎通知它中断。"""
        pending: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        started, stopped = asyncio.Event(), asyncio.Event()
        calls: list[str] = []

        async def wait_for_reply() -> None:
            """用事件确定中断点，避免依赖机器速度或猜测协程执行顺序。"""
            started.set()
            try:
                await pending
            finally:
                stopped.set()

        class Checks(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                calls.append(request.call_ref)
                if job.parent_ref:
                    await wait_for_reply()
                return ToolResult("ok")

        class ChildModel(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if request.trace_id != "task_test" and phase == "model":
                    await wait_for_reply()
                return await super().generate_turn(request)

        class CancelDuringQuery(FlatToolCatalog):
            async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
                if tool_ref == query:
                    await started.wait()
                    pending.cancel()
                    await stopped.wait()
                return await super().argument_issues(tool_ref, arguments_json)

        def respond(request: ModelRequest) -> ModelTurn:
            last = request.messages[-1]
            if request.trace_id != "task_test":
                return turn(call("check", "read")) if last.role is MessageRole.USER else turn(answer="ok")
            if last.role is MessageRole.USER:
                return turn(call("assign", "agent.delegate", {"goal": "读取检查结果", "role": "reader"}))
            if last.tool_ref == "agent.delegate":
                child = json.loads(last.content_text)["job_ref"]
                return turn(call("query", query, {"job_ref": child}), call("later", "read"))
            return turn(answer="完成")

        tools = Checks(safe=False)
        tools.catalog = CancelDuringQuery(tools.catalog.specs)
        journal = Journal(replace(snapshot(), limits=RuntimeLimits(active_children=1)))
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(engine(journal, ChildModel(respond), tools).run(), timeout=5)
        self.assertTrue(stopped.is_set())
        self.assertEqual(calls, ["check"] if phase == "tool" else [])
        parent, child = journal.value.jobs
        # 子任务在查询参数校验期间中断，父任务尚未登记此次查询。
        self.assertEqual([item.state for item in parent.calls], ["pending", "pending"])
        self.assertTrue(all(item.execution_ref is None for item in parent.calls))
        self.assertEqual(child.model_inflight, phase == "model")
        if phase == "tool":
            self.assertEqual(child.calls[0].state, "running")
        # 等待操作可在新引擎中恢复，原子任务的未知结果不能被重放。
        if query == "agent.wait":
            resumed = Tools(safe=False)
            result = await engine(journal, Model(respond), resumed).run()
            restored = result.job(child.job_ref)
            self.assertEqual(restored.status, JobStatus.BLOCKED)
            self.assertEqual(restored.reason, f"{phase}_result_unknown")
            self.assertEqual(restored.calls, child.calls)
            self.assertEqual(resumed.calls, ["later"])
            self.assertEqual(result.delegations, 1)

    async def test_child_reply_loss_preserves_identity_and_recovery_policy(self) -> None:
        """子任务写入后丢回执，父任务不得把未知结果当成普通失败或再次委派。"""
        for mode in ("default", "retry", "withdrawn", "limited"):
            with self.subTest(mode=mode):
                await self.check_child_recovery(mode)

    async def check_child_recovery(self, mode: str) -> None:
        writes: list[str] = []
        observed = []

        class Writes(Tools):
            async def execute(self, job, request):
                writes.append(job.record_for(request).reference)
                if len(writes) == 1:
                    raise ConnectionError("child reply lost")
                return ToolResult("confirmed")

        def respond(request):
            last = request.messages[-1]
            if request.trace_id != "task_test":
                return turn(call("once", "read")) if last.role is MessageRole.USER else turn(answer="ok")
            if last.role is MessageRole.USER:
                return turn(call("delegate", "agent.delegate", {"goal": "登记", "role": "verifier"}))
            report = json.loads(last.content_text)
            if last.tool_ref == "agent.delegate":
                return turn(call("wait", "agent.wait", {"job_ref": report["job_ref"]}))
            observed.append((report["status"], report["reason"]))
            if last.tool_ref == "agent.wait":
                return turn(call("check", "agent.read", {"job_ref": report["job_ref"]}))
            return turn(answer="ok")

        # 三次额度仅够委派、等待和首次写入。恢复时父任务不能为等待再登记尝试。
        initial = replace(snapshot(), limits=RuntimeLimits(tool_calls=3)) if mode == "limited" else snapshot()
        journal, model = Journal(initial), Model(respond)
        tools = Writes(safe=mode != "default")
        with self.assertRaisesRegex(ConnectionError, "child reply lost"):
            await engine(journal, model, tools).run()
        child = journal.value.jobs[1]
        self.assertIs(child.status, JobStatus.RUNNING)
        self.assertEqual(child.calls[0].state, "running")
        self.assertEqual(observed, [])
        original = child.calls[0].reference
        self.assertEqual(writes, [original])
        restored = await engine(journal, model, Writes(safe=mode != "withdrawn")).run()
        child = restored.jobs[1]
        self.assertEqual((len(restored.jobs), restored.delegations), (2, 1))
        if mode == "retry":
            self.assertEqual(writes, [original, original])
            self.assertEqual(observed, [("completed", None)] * 2)
        else:
            self.assertEqual((child.status, child.reason), (JobStatus.BLOCKED, "tool_result_unknown"))
            self.assertEqual(child.calls[0].reference, original)
            self.assertEqual(writes, [original])
            if mode == "limited":
                self.assertEqual((restored.jobs[0].status, restored.tool_calls), (JobStatus.BLOCKED, 3))
                self.assertEqual(observed, [])
            else:
                self.assertEqual(observed, [("blocked", "tool_result_unknown")] * 2)
        self.assertEqual(await engine(journal, model, tools).run(), restored)

    async def test_ordinary_oversize_never_reaches_the_adapter(self) -> None:
        """不可折叠的初始输入超限时不登记尝试，也不依赖模型端口再次核对。"""
        initial = RuntimeConfiguration(limits=RuntimeLimits(input_bytes=1024, delegations=0)).start("r", "x" * 2048)
        journal = Journal(initial)
        model = Model(lambda _: turn(answer="unexpected"))
        with self.assertRaises(ModelInputTooLarge):
            await engine(journal, model, Tools()).run()
        self.assertEqual((journal.events, model.requests, journal.value.model_calls), ([], [], 0))

    async def test_unknown_non_idempotent_call_is_blocked(self) -> None:
        """根调用结果未知且不可重试时，原调用和待恢复子任务均不得派发。"""
        journal = Journal(snapshot())
        delegate = call("create", "agent.delegate", {"goal": "核对", "role": "reader"})
        model = Model(lambda request: turn(delegate, call("external", "read"))
                      if request.trace_id == journal.value.root_ref else turn(call("child", "read")))
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, Tools(interrupt="external", safe=False)).run()
        # 新目录放宽限制也不能追溯授予原调用重试资格。
        resumed = Tools(safe=True)
        result = await engine(journal, model, resumed).run()
        self.assertEqual(resumed.calls, [])
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(result.job("task_test").reason, "tool_result_unknown")
        self.assertIs(result.jobs[1].status, JobStatus.CANCELLED)

    async def test_invalid_model_plan_never_reaches_dispatch(self) -> None:
        """结构化回答不能带工具。历史、临时消息和宿主观测的调用编号均不可复用。"""
        observation = HostToolObservation("summary", "资料摘要")

        class WithContext(Tools):
            def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
                return context

        for context, expected in (
            (ModelRequestContext(response_schema_json='{"type":"object"}'), []),
            (ModelRequestContext(messages=observation.exchange(())), []),
            (ModelRequestContext(host_observation=observation), []),
            (ModelRequestContext(), ["first"]),
        ):
            with self.subTest(context=context):
                def produce(request: ModelRequest) -> ModelTurn:
                    refs = (c.call_ref for m in request.provider_messages() for c in m.tool_calls)
                    return turn(call(next(refs, "first"), "read"))

                tools = WithContext()
                result = await engine(Journal(snapshot()), Model(produce), tools).run()
                self.assertEqual(tools.calls, expected)
                self.assertIs(result.jobs[0].status, JobStatus.BLOCKED)
                self.assertEqual(result.jobs[0].reason, "model_response_invalid")

    async def test_restored_plan_cannot_gain_a_new_operation(self) -> None:
        """计划只开放读取，即使恢复时允许写入也不能执行原轮越界操作。"""
        notes = define_tool(tool_ref="notes", description="笔记", selector="action",
                            operations=(ToolOperation("read"), ToolOperation("write")),
                            parameters={"type": "object", "required": ["action"], "properties": {
                                "action": {"type": "string", "enum": ["read", "write"]}}})

        class ReadOnly(Tools):
            def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
                return (notes.for_operations("read"),)

        journal = Journal(snapshot(), interrupt_after="model_completed")
        model = Model(lambda r: turn(call("edit", "notes", {"action": "write"})))
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, ReadOnly(notes)).run()
        tools = Tools(notes)
        resumed = Model(lambda r: turn(answer="结束"))
        await engine(Journal(journal.value), resumed, tools).run()
        self.assertEqual(tools.calls, [])
        self.assertEqual(resumed.requests[0].messages[-1].content_text, tools.unavailable_result.content_text)

    async def test_first_terminal_receipt_closes_the_batch_atomically(self) -> None:
        """首个有效终态与回执同时保存，恢复时不执行同批剩余调用。"""
        class FinishingTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                return ToolResult("结束", outcome=status, outcome_json="{}",
                                  reason="paused" if status is JobStatus.BLOCKED else None)

        for status in (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.BLOCKED):
            with self.subTest(status=status):
                journal, tools = Journal(snapshot()), FinishingTools()
                model = Model(lambda _: turn(call("finish", "read"), call("later", "read")))
                await engine(journal, model, tools).run()
                self.assertEqual(journal.events[-1].kind, "tool_completed")
                result = await engine(journal, model, tools).run()
                self.assertIs(result.jobs[0].status, status)
                self.assertEqual(tools.calls, ["finish"])
                self.assertIsNone(result.jobs[0].calls[1].execution_ref)
                with self.assertRaises(ValueError):
                    replace(result.jobs[0], status=JobStatus.RUNNING, outcome_json=None, reason=None)

    async def test_unavailable_tool_is_not_dispatched_even_if_model_returns_it(self) -> None:
        """模型忽略能力目录时核心仍拒绝派发，完整调用及反馈保留原身份。"""
        journal, tools = Journal(snapshot()), Tools()
        model = Model(lambda request: turn(call("forbidden", "write"))
                      if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                      else turn(answer="完成"))
        result = await engine(journal, model, tools).run()
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.tool_calls, 1)
        reply, = (message for message in model.requests[-1].messages if message.role is MessageRole.TOOL)
        self.assertEqual(reply.tool_call_ref, "forbidden")
        self.assertEqual(reply.content_text, tools.unavailable_result.content_text)

    async def test_child_cannot_execute_root_only_tool(self) -> None:
        """独立子任务的能力上限在服务端执行，不能由伪造工具名绕过。"""
        journal = Journal(snapshot())

        root_only = define_tool(tool_ref="root.only", description="仅根任务可用", parameters={"type": "object"},
                                operations=(ToolOperation("execute", delegatable=False),))

        def produce(request: ModelRequest) -> ModelTurn:
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if request.trace_id.startswith("child_"):
                return turn(call("forged", "root.only")) if not replies else turn(answer="子任务结束")
            if not replies:
                return turn(call("create", "agent.delegate", {"goal": "读取", "role": "reader"}))
            if len(replies) == 1:
                return turn(call("wait", "agent.wait", {"job_ref": json.loads(replies[0].content_text)["job_ref"]}))
            return turn(answer="根任务结束")

        tools, model = Tools(root_only), Model(produce)
        result = await engine(journal, model, tools).run()
        child, = (job for job in result.jobs if job.parent_ref is not None)
        for request in model.requests:
            offered = {tool.tool_ref for tool in request.tools}
            self.assertIn("read", offered)
            self.assertEqual("root.only" in offered, request.trace_id == result.root_ref)
        self.assertEqual(tools.calls, [])
        self.assertIs(child.status, JobStatus.COMPLETED)
        tool_reply = next(message.content_text for message in child.messages if message.role is MessageRole.TOOL)
        self.assertEqual(tool_reply, tools.unavailable_result.content_text)

    async def test_delegate_returns_reference_and_child_runs_independently(self) -> None:
        """委派落库后中断仍复用原子任务与父引用，不重发已耗尽的委派额度。"""
        journal = Journal(replace(snapshot(), limits=RuntimeLimits(delegations=1)), interrupt_after="job_created")
        def produce(request: ModelRequest) -> ModelTurn:
            if request.trace_id.startswith("child_"):
                goal = next(message for message in request.messages if message.role is MessageRole.USER)
                self.assertEqual(goal.content_text, "核对第二份资料")
                return turn(answer="第二份资料核对完成")
            replies = [item for item in request.messages if item.role is MessageRole.TOOL]
            if not replies:
                self.assertTrue({tool.tool_ref for tool in request.tools}.isdisjoint({"agent.read", "agent.wait"}))
                return turn(call("delegate", "agent.delegate", {"goal": "核对第二份资料", "role": "verifier"}))
            if len(replies) == 1:
                self.assertLessEqual({"agent.read", "agent.wait"}, {tool.tool_ref for tool in request.tools})
                reference = json.loads(replies[0].content_text)["job_ref"]
                return turn(call("wait", "agent.wait", {"job_ref": reference}))
            self.assertIn("第二份资料核对完成", replies[-1].content_text)
            return turn(answer="综合完成")
        model = Model(produce)
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, Tools()).run()
        before = next(job for job in journal.value.jobs if job.parent_ref is not None)
        result = await engine(journal, model, Tools()).run()
        child = next(job for job in result.jobs if job.parent_ref is not None)
        self.assertEqual(child.job_ref, before.job_ref)
        self.assertEqual(len(result.jobs), 2)
        self.assertEqual(child.created_by_call_ref, before.created_by_call_ref)
        self.assertIs(child.status, JobStatus.COMPLETED)
        self.assertEqual(child.role, "verifier")
        self.assertNotEqual(child.messages[0].content_text, result.job(result.root_ref).messages[0].content_text)
        self.assertEqual(result.delegations, 1)
        self.assertEqual(result.tool_calls, 3)
        self.assertEqual(result.model_calls, 4)

    async def test_agent_wait_uses_shared_deadline_without_polling(self) -> None:
        """子任务耗时 25 个逻辑秒，父任务等待一次即可收到结果。"""
        clock = LogicalClock()
        initial = replace(snapshot(), deadline_unix=clock.now + 600)
        release_child = asyncio.Event()

        class DelayedModel(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if request.trace_id != initial.root_ref:
                    await release_child.wait()
                    return turn(answer="独立核对完成")
                return await super().generate_turn(request)

        def produce(request: ModelRequest) -> ModelTurn:
            latest = request.messages[-1]
            if latest.role is MessageRole.USER:
                return turn(call("delegate", "agent.delegate", {"goal": "核对资料", "role": "verifier"}))
            if latest.tool_ref == "agent.delegate":
                return turn(call("wait", "agent.wait", {"job_ref": json.loads(latest.content_text)["job_ref"]}))
            self.assertEqual(json.loads(latest.content_text)["status"], "completed")
            return turn(answer="已收集子任务结果")

        async def logical_wait_for(awaitable: asyncio.Future[object], *, timeout: float) -> object:
            self.assertGreater(timeout, 25)
            clock.now += 25
            release_child.set()
            return await awaitable

        self.enterContext(patch.object(engine_module, "wait_for", logical_wait_for))
        runtime = RuntimeEngine(initial, model=DelayedModel(produce), journal=Journal(initial), tools=Tools(),
                                authorization=Authorization(), clock=clock)
        result = await runtime.run()
        self.assertEqual([job.status for job in result.jobs], [JobStatus.COMPLETED, JobStatus.COMPLETED])
        self.assertEqual((result.model_calls, result.tool_calls, result.delegations), (4, 2, 1))
        self.assertEqual(result.deadline_unix, initial.deadline_unix)
        self.assertEqual(runtime._remaining(), 575.0)

    async def test_agent_read_is_immediate_and_cancelled_wait_keeps_the_shared_deadline(self) -> None:
        """read 立即返回 running，取消 wait 不取消成员，也不会重置根截止。"""
        clock = LogicalClock()
        base = snapshot()
        deadline = clock.now + 600
        child = RuntimeJob(
            "child_wait_test", "独立成员", (ModelMessage(role=MessageRole.USER, content_text="独立成员"),),
            parent_ref=base.root_ref, created_by_call_ref="delegate", depth=1,
        )
        initial = replace(base, deadline_unix=deadline, jobs=(*base.jobs, child), delegations=1)
        journal = Journal(initial)
        release_child, first_wait_started, never = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def child_worker() -> None:
            await release_child.wait()

        worker = asyncio.create_task(child_worker())
        runtime = RuntimeEngine(initial, model=Model(lambda request: turn()), journal=journal,
                                tools=Tools(), authorization=Authorization(), clock=clock)
        runtime._workers[child.job_ref] = worker
        wait_timeouts: list[float] = []

        async def logical_wait_for(awaitable: asyncio.Future[object], *, timeout: float | None) -> object:
            self.assertIsNotNone(timeout)
            wait_timeouts.append(timeout)
            if len(wait_timeouts) == 1:
                clock.now += 30.0
                first_wait_started.set()
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    awaitable.cancel()
                    raise
            clock.now += timeout
            awaitable.cancel()
            raise TimeoutError

        self.enterContext(patch.object(engine_module, "wait_for", logical_wait_for))
        parent = initial.job(initial.root_ref)

        async def read_child(reference: str, tool: str) -> ToolResult:
            request = call(reference, tool, {"job_ref": child.job_ref})
            record = CallRecord(request, operation_id="execute", attempts=1, execution_ref="execution_" + reference)
            planned = replace(parent, messages=(*parent.messages, turn(request).message), calls=(record,))
            return await runtime._read_child(planned, request)

        read_result = await read_child("read", "agent.read")
        self.assertEqual(json.loads(read_result.content_text)["status"], "running")
        self.assertEqual(json.loads(read_result.content_text)["call_attempt_ref"], "execution_read_1")
        self.assertEqual(wait_timeouts, [])
        self.assertFalse(worker.done())

        first_wait = asyncio.create_task(read_child("wait_one", "agent.wait"))
        await first_wait_started.wait()
        first_wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first_wait
        remaining_after_cancel = runtime._remaining()
        self.assertLess(remaining_after_cancel, 600.0)
        self.assertEqual(runtime.snapshot.deadline_unix, deadline)
        self.assertFalse(worker.done())

        timed_out_result = await read_child("wait_two", "agent.wait")
        self.assertEqual(json.loads(timed_out_result.content_text)["status"], "running")
        self.assertEqual(len(wait_timeouts), 2)
        self.assertLess(wait_timeouts[1], wait_timeouts[0])
        self.assertEqual(clock.now, deadline)
        self.assertEqual(runtime.snapshot.deadline_unix, deadline)
        with self.assertRaises(RuntimeBudgetExhausted):
            runtime._remaining()
        self.assertFalse(worker.done())

        release_child.set()
        await worker

    async def test_restored_child_scheduling_failure_reclaims_owned_workers(self) -> None:
        """后续恢复调度失败仍回收已创建成员，并关闭未交付协程，原异常不被清理替换。"""
        for failure_type in (RuntimeError, asyncio.CancelledError):
            with self.subTest(failure_type=failure_type):
                await self.check_schedule_failure(failure_type)

    async def check_schedule_failure(self, failure_type: type[BaseException]) -> None:
        base = snapshot()
        children = tuple(RuntimeJob(
            f"child_{index}", "独立成员", (ModelMessage(role=MessageRole.USER, content_text="独立成员"),),
            parent_ref=base.root_ref, created_by_call_ref=f"create_{index}", depth=1,
        ) for index in range(2))
        journal = Journal(replace(base, jobs=(*base.jobs, *children), delegations=2))
        model = Model(lambda request: turn(answer="完成"))
        runtime = engine(journal, model, Tools())
        scheduled: list[asyncio.Task[None]] = []
        operations: list[CoroutineType[Any, Any, None]] = []
        original_create_task = asyncio.create_task
        failure = failure_type("synthetic_child_schedule_failure")

        def fail_second(operation: "CoroutineType[Any, Any, None]", *, name: str) -> asyncio.Task[None]:
            """仅第二个协程无法交付给调度器，第一个仍由真实事件循环持有。"""
            if name == "agent-" + base.root_ref:
                return original_create_task(operation, name=name)
            operations.append(operation)
            if len(operations) == 2:
                raise failure
            task = original_create_task(operation, name=name)
            scheduled.append(task)
            return task

        try:
            with patch.object(asyncio, "create_task", fail_second), self.assertRaises(failure_type) as caught:
                await runtime.run()
            self.assertIs(caught.exception, failure)
            self.assertEqual(len(scheduled), 1)
            self.assertTrue(scheduled[0].cancelled())
            self.assertEqual(len(operations), 2)
            self.assertTrue(all(operation.cr_frame is None for operation in operations))
            self.assertEqual(journal.events, [])
            self.assertEqual(model.requests, [])
        finally:
            for worker in scheduled:
                worker.cancel()
            await asyncio.gather(*scheduled, return_exceptions=True)
            for operation in operations:
                operation.close()

    async def test_parent_exit_cancels_independent_children(self) -> None:
        """根答案采用时将尚在执行的子任务一并取消，避免迟到结果继续写入。"""
        journal = Journal(snapshot())
        model = Model(lambda request: turn(call("delegate", "agent.delegate", {"goal": "读取", "role": "reader"}))
                      if request.trace_id == "task_test"
                      and not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                      else turn(answer="完成"))
        result = await engine(journal, model, Tools()).run()
        self.assertIs(result.job(result.root_ref).status, JobStatus.COMPLETED)
        self.assertTrue(all(job.status is not JobStatus.RUNNING for job in result.jobs))

    async def test_intermediate_parent_exit_cancels_grandchild_and_rejects_late_result(self) -> None:
        """任意子任务终止都关闭其后代，外呼抑制取消后返回也不能重新写入模型结果。"""
        for status in (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.FAILED, JobStatus.BLOCKED):
            with self.subTest(status=status):
                await self.check_parent_exit(status)

    async def check_parent_exit(self, status: JobStatus) -> None:
        grandchild_started, parent_closed, late_result = asyncio.Event(), asyncio.Event(), asyncio.Event()
        base = snapshot()
        child = RuntimeJob("child_A", "子目标", (ModelMessage(role=MessageRole.USER, content_text="子目标"),),
                           parent_ref=base.root_ref, created_by_call_ref="create_A", depth=1)
        grandchild = RuntimeJob("child_G", "孙目标", (ModelMessage(role=MessageRole.USER, content_text="孙目标"),),
                                parent_ref=child.job_ref, created_by_call_ref="create_G", depth=2)

        class ObservedJournal(Journal):
            async def save(self, value: RuntimeSnapshot, event: RuntimeEvent, *, expected=None) -> None:
                await super().save(value, event, expected=expected)
                if value.job(child.job_ref).status is not JobStatus.RUNNING:
                    parent_closed.set()

        class IndependentModel(Model):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if request.trace_id == grandchild.job_ref:
                    grandchild_started.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        late_result.set()
                        return turn(answer="取消后到达的孙任务结果")
                if request.trace_id == child.job_ref:
                    await grandchild_started.wait()
                    if status is JobStatus.FAILED:
                        raise RuntimeError("controlled_child_failure")
                    return turn(answer="子结果")
                await parent_closed.wait()
                await late_result.wait()
                return turn(answer="根完成")

        class ChildTools(Tools):
            async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
                if job.job_ref == child.job_ref and status is JobStatus.BLOCKED:
                    return ToolResult("", outcome=status, outcome_json="{}", reason="blocked")
                if job.job_ref == child.job_ref and status is JobStatus.WAITING_INPUT:
                    return ToolResult("需要补充", outcome=JobStatus.WAITING_INPUT, outcome_json='{"question":"补充？"}')
                return await super().finalize(job, message)

        journal = ObservedJournal(RuntimeSnapshot(base.root_ref, base.deadline_unix, base.limits,
                                                 (*base.jobs, child, grandchild), delegations=2))
        runtime = RuntimeEngine(journal.value, model=IndependentModel(lambda request: turn()), journal=journal,
                                tools=ChildTools(safe=False), authorization=Authorization())
        result = await runtime.run()
        self.assertIs(result.job(child.job_ref).status, status)
        self.assertIs(result.job(grandchild.job_ref).status, JobStatus.CANCELLED)
        self.assertIsNone(result.job(grandchild.job_ref).outcome_json)
        self.assertFalse(any(event.job_ref == grandchild.job_ref and event.kind == "model_completed"
                             for event in journal.events))
