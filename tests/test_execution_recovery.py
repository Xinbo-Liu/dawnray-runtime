"""在任务推进的不同阶段模拟中断。对照已保存的进度和服务收到的请求，判断恢复时哪些步骤可以继续、哪些需要先核实。"""

import asyncio
import json
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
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
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown
from dawnray_runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    execution_window,
    remaining_execution_seconds,
)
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
from dawnray_runtime.reconciliation import reconcile_call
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
    """为每次测试调用分配独立的编号，便于断言回执是否与原请求匹配。"""
    return ToolCall(call_ref=reference, tool_ref=tool, arguments_json=json.dumps(arguments or {}))


def turn(*calls: ToolCall, answer: str = "") -> ModelTurn:
    """构造一轮助手回复，保留本轮计划中的全部调用。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer, tool_calls=calls))


def snapshot() -> RuntimeSnapshot:
    """固定受理时的截止时间和整棵任务树可用的次数，便于比较恢复前后的变化。"""
    return RuntimeConfiguration(timeout_seconds=600).start("task_test", "检索并回答")


def request_payload(request: ModelRequest) -> str:
    """完整日志要保留请求原文和字段顺序。应用没有提供观测信息时，日志也不应多出这个字段。"""
    data = asdict(request)
    if request.host_observation is None:
        del data["host_observation"]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class Journal:
    """每次提交都先序列化再读回，确保恢复依赖的是能保存下来的数据。"""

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
    """根据实际收到的消息生成下一轮回复，并保留请求以检查恢复后模型看到的历史。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        super().__init__(produce)
        self.requests: list[ModelRequest] = []

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        return await super().generate_turn(request)


class LogicalClock:
    """由测试推进时钟，精确控制任务在哪一步到期。"""

    now = 1000.0

    def __call__(self) -> float:
        return self.now

    @contextmanager
    def drive(self) -> Iterator[None]:
        """同时推进业务时钟和事件循环。保留真实时间作等待上限，跳时不计为慢回调。"""
        loop = asyncio.get_running_loop()
        real_time = loop.time
        self.now = real_time()
        with (
            patch.object(loop, "time", lambda: max(self.now, real_time())),
            patch.object(loop, "slow_callback_duration", float("inf")),
            patch("dawnray_runtime.execution_budget.monotonic", self),
        ):
            yield


class Tools(LocalTools):
    """记录处理器实际收到的调用，以便比较不同恢复策略和中断位置下的执行次数。"""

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
    """从保存的副本恢复，沿用任务受理时确定的截止时间。"""
    return RuntimeEngine(journal.value, model=model, journal=journal, tools=tools, authorization=Authorization())


async def handle_group_error() -> None:
    """应用自行处理一项并发查询的失败，其他工作仍可正常完成。"""
    async def fail():
        raise ValueError("handled")

    try:
        async with asyncio.TaskGroup() as local:
            local.create_task(fail())
    except* ValueError:
        pass


async def run_nested(nested: RuntimeEngine, grouped: bool) -> None:
    """同一嵌套操作分别直接等待和交给任务组，检查两条路径向应用报告的结果。"""
    if grouped:
        async with asyncio.TaskGroup() as group:
            group.create_task(nested.run())
    else:
        await nested.run()
    raise AssertionError("嵌套操作尚未确认")


def parallel_reads(root: str) -> Model:
    """父任务在委派后继续执行，让两笔调用可以同时等待回执或日志确认。"""
    def plan(request):
        if request.trace_id != root:
            return turn(call("child", "read"))
        delegate = call("delegate", "agent.delegate", {"goal": "检查", "role": "reader"})
        return turn(delegate, call("parent", "read"))

    return Model(plan)


def three_generations() -> RuntimeSnapshot:
    """恢复一棵三层任务树，让中间任务先于根任务结束。"""
    base = snapshot()
    child = RuntimeJob("child_A", "子目标", (ModelMessage(role=MessageRole.USER, content_text="子目标"),),
                       parent_ref=base.root_ref, created_by_call_ref="create_A", depth=1)
    grandchild = RuntimeJob("child_G", "孙目标", (ModelMessage(role=MessageRole.USER, content_text="孙目标"),),
                            parent_ref=child.job_ref, created_by_call_ref="create_G", depth=2)
    return replace(base, jobs=(*base.jobs, child, grandchild), delegations=2)


class SnapshotTests(unittest.TestCase):
    def test_only_bound_operations_can_start_or_succeed(self) -> None:
        """尚未选定操作的调用可以等待或被拒绝，但既不能记作一次结果未知的尝试，也不能生成成功回执。"""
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
        """快照字段损坏时应停止恢复，不能把任务当成刚开始执行，也不能重新分配已经用掉的次数。"""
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
        """原策略已禁止重发。即使工具目录暂时不可用，仍应能保存阻塞原因并向服务核实结果。"""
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
        """工具缺失、操作选择错误或普通参数有误，都在登记尝试前拒绝。恢复后只执行同一批的下一项。"""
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
        """恢复时即使新增了同名工具，也不能替原计划补选当时并不存在的操作。"""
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
        """在调用工具前后分别撤销权限，重读快照时应能区分请求尚未发出和发出后才失去权限。"""
        class Denied(RuntimeExecutionInterrupted):
            """应用在授权检查中抛出的中断异常。"""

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
        """登记新一轮时会清空旧批次。若授权依赖旧批次，保存后就不能再向模型提供该工具。"""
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
        """即使应用仍允许访问，实际发送给模型的请求也不能含有定义或处理器已被撤销的工具。"""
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
        """等待登记提交时，目录或绑定可能改变。此时既不能调用旧处理器，也不能临时改用新处理器。"""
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
        """工具登记后读取处理器失败，请求尚未发出。恢复时可以沿用原执行标识，无需向外部服务核实。"""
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
        """记录请求未发出时也要核对写入权。若保存失败，恢复必须以上次确认的尝试为准。"""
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
        """即使历史很长，生成结构化回答时也不能重新提供工具。恢复后仍须沿用折叠索引和原对象 Schema。"""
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
        """仅 Schema 就超出输入上限时，应在登记模型尝试前停止。"""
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
        """预检超限后，只对缩短的请求再次预检。工具仍只执行一次，无法继续折叠时报告输入超限。"""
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
        """两个任务都已通过预检，但第一个还在等待提交。最后一份完整请求日志应留给实际先登记的任务。"""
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
        """限制日志长度只会省略第二次请求的正文，模型仍应收到修订要求。"""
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
        """从登记到实际调用期间，另一个运行者都不能接手同一批任务。"""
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
        """没有剩余次数时直接记录阻塞原因。即使还有次数，编码时已到期也不能提交新的登记。"""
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

    async def test_grouped_save_failure_invalidates_the_writer(self) -> None:
        """登记未获确认时，即使驱动同时报告取消，原引擎也不能再次登记或派发。"""
        class Driver(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "tool_started":
                    attempts.append(event.call_ref)
                    raise failures
                await super().save(value, event, expected=expected)

        for sibling in (OSError("disconnected"), asyncio.CancelledError("connection closed")):
            with self.subTest(sibling=type(sibling).__name__):
                attempts, tools = [], Tools(safe=False)
                failures = BaseExceptionGroup("save", [OSError("lost reply"), sibling])
                runtime = engine(Driver(snapshot()), Model(lambda _: turn(call("one", "read"))), tools)
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
                    await runtime.run()
                self.assertIs(caught.exception.__cause__, failures)
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                    await runtime.run()
                self.assertEqual((attempts, tools.calls), (["one"], []))

    async def test_deadline_during_save_prevents_dispatch(self) -> None:
        """开始事件虽然已经保存，提交返回时若已到期，就不能再调用相应的模型或工具。"""
        for stage in ("model_started", "tool_started"):
            with self.subTest(stage=stage):
                await self.check_deadline_during_save(stage)

    async def check_deadline_during_save(self, stage: str) -> None:
        """让每个阶段使用独立的日志和时钟，在指定事件提交时把时钟推进到截止时间。"""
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
        if stage == "tool_started":
            self.assertIsNotNone(journal.value.jobs[0].blocked_call)
        else:
            self.assertFalse(any(e.kind == "job_blocked" for e in journal.events))

    async def test_terminal_receipt_confirmed_after_deadline_is_kept_for_recovery(self) -> None:
        """末笔保存确认时已经到期。本次报告超时，重读仍能直接使用回执。"""
        class Closing(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                return ToolResult("posted", outcome=JobStatus.COMPLETED, outcome_json="{}")

        for event in ("tool_completed", "job_finished"):
            with self.subTest(event=event):
                journal, tools = Journal(snapshot()), Closing(safe=False)
                plan = turn(call("post", "read")) if event == "tool_completed" else turn(answer="done")
                model = Model(lambda _: plan)

                def clock():
                    deadline = journal.value.deadline_unix
                    return deadline if journal.events and journal.events[-1].kind == event else deadline - 60

                runtime = RuntimeEngine(journal.value, model=model, journal=journal, tools=tools,
                                        authorization=Authorization(), clock=clock)
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await runtime.run()
                self.assertEqual(runtime.snapshot, journal.value)
                self.assertEqual(journal.events[-1].kind, event)
                restored = await engine(journal, model, tools).run()
                self.assertIs(restored.jobs[0].status, JobStatus.COMPLETED)
                self.assertEqual(len(model.requests), 1)
                self.assertEqual(tools.calls, ["post"] if event == "tool_completed" else [])

    async def test_deadline_keeps_the_original_attempt_and_stops_the_batch(self) -> None:
        """到期后无论收到异常还是迟到的回执，都不能启动下一步，也不能把结果未知的调用记成失败。"""
        clock = LogicalClock()

        class Late(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                clock.now = initial.deadline_unix
                if failure is not None:
                    raise failure
                return ToolResult("late")

        for failure in (None, RuntimeBudgetExhausted("deadline_exhausted"), TimeoutError(), ConnectionError()):
            initial = snapshot()
            clock.now = initial.deadline_unix - 60
            journal, tools = Journal(initial), Late(safe=False)
            model = Model(lambda _: turn(call("one", "read"), call("two", "read")))
            runtime = RuntimeEngine(initial, model=model, tools=tools, journal=journal,
                                    authorization=Authorization(), clock=clock)
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted", msg=repr(failure)):
                await runtime.run()
            self.assertEqual((len(model.requests), tools.calls), (1, ["one"]))
            self.assertEqual(journal.value, runtime.snapshot)
            self.assertEqual((journal.value.tool_calls, journal.value.deadline_unix), (1, initial.deadline_unix))
            record = journal.value.jobs[0].blocked_call
            self.assertIsNotNone(record)
            start, end = journal.events[-2:]
            self.assertEqual((start.kind, end.kind), ("tool_started", "job_blocked"))
            self.assertEqual(read_attempt(start), read_attempt(end))
            self.assertEqual(read_attempt(end).attempt_ref, record.attempt_ref)
            self.assertEqual(journal.value.jobs[0].calls[1].attempts, 0)

    async def test_wait_timeout_uses_the_limit_that_governed_the_wait(self) -> None:
        """事件循环先报告超时，读钟仍有余量。只在操作自身到期时阻塞允许安全重试的调用。"""
        class Waiting(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                await asyncio.Future()

        for own_first in (False, True):
            journal, wall, tools = Journal(snapshot()), LogicalClock(), Waiting()
            wall.now = journal.value.deadline_unix - (0.1 if own_first else 60)
            runtime = RuntimeEngine(journal.value, model=Model(lambda _: turn(call("read", "read"))),
                                    journal=journal, tools=tools, authorization=Authorization(), clock=wall)
            with (
                self.subTest(own_first=own_first),
                patch("dawnray_runtime.execution_budget.monotonic", return_value=monotonic()),
            ):
                async with asyncio.timeout(3):
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                        async with execution_window(60 if own_first else 0.1):
                            await runtime.run()
                self.assertEqual(tools.calls, ["read"])
                self.assertEqual(journal.events[-1].kind, "job_blocked" if own_first else "tool_started")

    async def test_own_monotonic_deadline_blocks_safe_retry_even_if_wall_clock_lags(self) -> None:
        """整轮等待时间已经用完。即使快照时钟慢一毫秒，也不能把本层到期解释为上层提前停止。"""
        initial = snapshot()
        wall, elapsed = LogicalClock(), LogicalClock()
        wall.now = initial.deadline_unix - 10

        class Late(Tools):
            async def execute(self, job, request):
                elapsed.now += 10
                wall.now = initial.deadline_unix - 0.001
                return await super().execute(job, request)

        journal, tools = Journal(initial), Late()
        runtime = RuntimeEngine(initial, model=Model(lambda _: turn(call("one", "read"))), tools=tools,
                                journal=journal, authorization=Authorization(), clock=wall)
        with patch("dawnray_runtime.execution_budget.monotonic", elapsed):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await runtime.run()
        self.assertEqual(tools.calls, ["one"])
        self.assertEqual(journal.events[-1].kind, "job_blocked")
        self.assertEqual(journal.value.jobs[0].blocked_call.attempt_ref, read_attempt(journal.events[-2]).attempt_ref)

    async def test_independent_task_keeps_its_inherited_deadline_after_caller_returns(self) -> None:
        """调用方提前返回后，独立任务仍须按继承的期限停止，不能依赖上层转发取消。"""
        started = asyncio.Event()

        class Waiting(Tools):
            async def execute(self, job, request):
                started.set()
                await asyncio.Future()

        journal = Journal(snapshot())
        runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), Waiting(safe=False))
        async with execution_window(0.2):
            task = asyncio.create_task(runtime.run())
            await started.wait()
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await asyncio.wait_for(task, timeout=2)
        self.assertEqual(journal.events[-1].kind, "job_blocked")
        self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_outer_deadline_during_nested_block_save_preserves_unknown_commit(self) -> None:
        """内层收尾等到自身超时仍未获确认。外层也已到期，调用方仍须知道需要重读内层日志。"""
        clock, inner = LogicalClock(), snapshot()
        clock.now = inner.deadline_unix - 60

        class Late(Tools):
            async def execute(self, job, request):
                clock.now = inner.deadline_unix
                return await super().execute(job, request)

        class DelayedAck(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "job_blocked":
                    await asyncio.Future()

        class Nested(Tools):
            async def execute(self, job, request):
                await runtime.run()
                raise AssertionError("内层写入尚未确认")

        journal, tools = DelayedAck(inner), Late(safe=False)
        model = Model(lambda _: turn(call("write", "read")))
        runtime = RuntimeEngine(inner, model=model, tools=tools, journal=journal,
                                authorization=Authorization(), clock=clock)
        outer = Journal(snapshot())
        with bind_execution_budget(ExecutionBudget.after(0.2)):
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                await engine(outer, model, Nested(safe=False)).run()
        self.assertEqual(tools.calls, ["write"])
        self.assertEqual(outer.events[-1].kind, "job_blocked")
        self.assertEqual([e.kind for e in journal.events[-2:]], ["tool_started", "job_blocked"])
        self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))
        self.assertIsNone(runtime.snapshot.jobs[0].blocked_call)

    async def test_tool_detects_parent_deadline_before_the_timer_runs(self) -> None:
        """工具检查剩余时间时，上层时限已到，但快照中的截止时间尚远。"""
        clock = LogicalClock()
        budget = ExecutionBudget(clock.now + 30)

        class Checking(Tools):
            async def execute(self, job, request):
                clock.now = budget.deadline
                remaining_execution_seconds(1)
                return await super().execute(job, request)

        nested, model = Journal(snapshot()), Model(lambda _: turn(answer="unexpected"))

        class CappedJournal(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "job_blocked":
                    self.remaining = remaining_execution_seconds(10)
                    # 日志可以限制自己的传输时间，但不能把收尾时限借给新业务。
                    try:
                        await engine(nested, model, Tools()).run()
                    except RuntimeBudgetExhausted:
                        pass
                await super().save(value, event, expected=expected)

        journal, tools = CappedJournal(snapshot()), Checking(safe=False)
        runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), tools)
        with patch("dawnray_runtime.execution_budget.monotonic", clock), bind_execution_budget(budget):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await runtime.run()
            with self.assertRaises(ExecutionBudgetExhausted):
                remaining_execution_seconds(1)
        self.assertEqual((nested.events, model.requests), ([], []))
        self.assertGreater(journal.remaining, 0)
        self.assertLessEqual(journal.remaining, engine_module._FINALIZATION_SECONDS)
        self.assertEqual(tools.calls, [])
        self.assertEqual(journal.value.jobs[0].reason, "tool_result_unknown")
        self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_cancellation_before_the_first_wait_prevents_finalization(self) -> None:
        """工具同步返回时已请求取消，入口随后才看到到期。不能用工作任务的结果覆盖取消。"""
        wall, state = LogicalClock(), snapshot()
        wall.now = state.deadline_unix - 5

        class Synchronous(Tools):
            async def execute(self, job, request):
                owner.cancel("shutdown")
                wall.now = state.deadline_unix
                return ToolResult("receipt", outcome=JobStatus.COMPLETED, outcome_json="{}")

        journal, loop = Journal(state), asyncio.get_running_loop()
        runtime = RuntimeEngine(state, journal=journal, model=Model(lambda _: turn(call("one", "read"))),
                                tools=Synchronous(safe=False), authorization=Authorization(), clock=wall)
        owner = asyncio.create_task(runtime.run())
        factory = loop.get_task_factory()
        try:
            loop.set_task_factory(asyncio.eager_task_factory)
            with self.assertRaises(asyncio.CancelledError) as caught:
                await owner
        finally:
            loop.set_task_factory(factory)
        self.assertTrue(owner.cancelled())
        self.assertEqual(caught.exception.args, ("shutdown",))
        self.assertEqual(journal.events[-1].kind, "tool_started")

    async def test_deadline_preserves_concurrent_host_cancellation(self) -> None:
        """引擎已因到期请求工作任务停止，任务退出期间应用也发出取消请求。"""
        class Waiting(Tools):
            async def execute(self, job, request):
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    owner.cancel("shutdown")
                    raise

        async def run():
            if outer_timer:
                async with execution_window(0.1):
                    await runtime.run()
            else:
                with bind_execution_budget(ExecutionBudget.after(0.1)):
                    await runtime.run()

        for outer_timer in (False, True):
            journal = Journal(snapshot())
            runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), Waiting(safe=False))
            with self.subTest(outer_timer=outer_timer):
                owner = asyncio.create_task(run())
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await asyncio.wait_for(owner, timeout=2)
                self.assertTrue(owner.cancelled())
                self.assertEqual(caught.exception.args, ("shutdown",))
                self.assertEqual(journal.events[-1].kind, "job_blocked")
                self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_authorization_cleanup_keeps_the_first_deadline_across_tasks(self) -> None:
        """读取前的授权先到期，退出时又跨过交付期限。后到的定时器不应打断清理或改变原因。"""
        clock = LogicalClock()

        async def authorize():
            async with execution_window(1, reason="authorization_timeout"):
                clock.now += 1.2
                try:
                    await asyncio.Future()
                finally:
                    # 交付期限可能在清理期间到达，也可能在授权已退出、异常还在传递时才到达。
                    if wait != "handoff":
                        clock.now += 1.2
                    if wait not in ("synchronous", "handoff"):
                        await release.wait()
                        await asyncio.sleep(0)
                    cleaned.set()

        async def handled():
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                await authorize()
            # 回调转而等待备用检查，到期仍未返回。
            await asyncio.Future()

        def on_completion(_):
            clock.now += 1.2

        async def deliver():
            async with execution_window(2, reason="delivery_timeout"):
                asyncio.get_running_loop().call_later(2.1, release.set)
                if wait == "direct":
                    await authorize()
                elif wait == "handled":
                    await asyncio.create_task(handled())
                elif wait == "task":
                    await asyncio.create_task(authorize())
                elif wait == "gather":
                    await asyncio.gather(authorize())
                elif wait in ("nested", "synchronous", "handoff"):
                    task = asyncio.create_task(authorize())
                    if wait == "handoff":
                        task.add_done_callback(on_completion)
                    await asyncio.gather(asyncio.gather(asyncio.gather(task)))
                else:
                    async with asyncio.TaskGroup() as group:
                        group.create_task(authorize())

        for wait in ("direct", "task", "gather", "nested", "synchronous", "handoff", "group", "handled"):
            with self.subTest(wait=wait), clock.drive():
                release, cleaned = asyncio.Event(), asyncio.Event()
                with self.assertRaises((RuntimeBudgetExhausted, ExceptionGroup)) as caught:
                    await asyncio.wait_for(deliver(), timeout=5)
                error = caught.exception
                if isinstance(error, ExceptionGroup):
                    error, = error.exceptions
                self.assertIsInstance(error, RuntimeBudgetExhausted)
                self.assertEqual(str(error), "authorization_timeout")
                self.assertTrue(cleaned.is_set())

    async def test_handled_timeout_lasts_only_until_the_callback_returns(self) -> None:
        """授权超时后改用备用检查。若本次交付未能按时结束，报告最早的超时，后续交付独立计时。"""
        clock = LogicalClock()

        async def deliver(finish):
            async with execution_window(3, reason="delivery_timeout"):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                    async with execution_window(1, reason="authorization_timeout"):
                        clock.now += 1.2
                if not finish:
                    async with execution_window(1, reason="inspection_timeout"):
                        clock.now += 2

        with clock.drive():
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                await deliver(finish=False)
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "inspection_timeout"):
                async with execution_window(4, reason="inspection_timeout"):
                    await deliver(finish=True)
                    clock.now += 3
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "delivery_timeout"):
                async with execution_window(1, reason="delivery_timeout"):
                    async with execution_window(3, reason="authorization_timeout"):
                        clock.now += 2

    async def test_snapshot_expiry_precedes_the_delivery_timeout(self) -> None:
        """系统时间先越过快照期限。回调改等备用检查后，交付超时不能覆盖已经发现的到期。"""
        clock, wall, state = LogicalClock(), LogicalClock(), snapshot()
        wall.now = state.deadline_unix - 5

        class Access(Authorization):
            async def check(self, job):
                wall.now = state.deadline_unix

        journal = Journal(state)
        runtime = RuntimeEngine(state, journal=journal, model=Model(lambda _: turn(answer="unexpected")),
                                tools=Tools(safe=False), authorization=Access(), clock=wall)
        with clock.drive(), self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            async with execution_window(10, reason="delivery_timeout"):
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await runtime.run()
                clock.now += 11
        self.assertFalse(journal.events)

    async def test_nested_authorization_can_wait_for_the_caller_to_release_resources(self) -> None:
        """调用方在退出时释放资源。独立授权任务即使先到期，也不能阻止调用方开始清理。"""
        clock = LogicalClock()

        async def check():
            # 处理过任务组异常后，独立任务仍需接收到期通知。
            await handle_group_error()
            clock.now += 1.2
            try:
                async with asyncio.timeout(3):
                    await asyncio.Future()
            finally:
                clock.now += 1.2
                await release.wait()
                cleaned.set()

        async def deliver():
            nonlocal task
            async with execution_window(2, reason="delivery_timeout"):
                task = asyncio.create_task(executor.execute(scope="orders", key="one", tool="post", arguments={},
                                                            authorize=check, invoke=unexpected))
                try:
                    await asyncio.shield(task)
                finally:
                    release.set()

        async def unexpected(reference):
            self.fail("授权尚未完成")

        for limit in (1, 3):
            task = None
            release, cleaned = asyncio.Event(), asyncio.Event()
            with self.subTest(limit=limit), TemporaryDirectory() as directory, clock.drive():
                path = Path(directory) / "calls.db"
                executor = ToolExecutor(path, delivery_timeout_seconds=limit)
                reason = "authorization_timeout" if limit == 1 else "delivery_timeout"
                try:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, reason):
                        await asyncio.wait_for(deliver(), timeout=4)
                finally:
                    if task is not None:
                        with self.assertRaisesRegex(RuntimeBudgetExhausted, reason):
                            await asyncio.wait_for(task, timeout=4)
                self.assertTrue(cleaned.is_set())
                self.assertFalse(path.exists())

    async def test_nested_failure_handoff_does_not_restore_business_time(self) -> None:
        """清理跨过外层期限时，仍须报告提交失败。等待链长短和完成回调耗时都不应改变结果。"""
        class CommitFailure(RuntimeExecutionInterrupted):
            def __bool__(self):
                # 日志可以自行定义中断子类。异常的真值不表示提交是否成功。
                return False

        clock = LogicalClock()

        async def save():
            async with execution_window(1):
                clock.now += 1.2
                try:
                    await asyncio.Future()
                finally:
                    clock.now += 1.2
                    await release.wait()
                    raise failure

        def on_completion(_):
            clock.now += delay

        async def check():
            async with execution_window(2, reason="authorization_timeout"):
                task = asyncio.create_task(save())
                task.add_done_callback(on_completion)
                try:
                    await asyncio.gather(asyncio.gather(task))
                finally:
                    with self.assertRaises(ExecutionBudgetExhausted):
                        remaining_execution_seconds(1)

        async def deliver():
            async with execution_window(2, reason="delivery_timeout"):
                asyncio.get_running_loop().call_later(2.1, release.set)
                await asyncio.gather(asyncio.gather(check()))

        for delay in (0, 1):
            with self.subTest(delay=delay), clock.drive():
                failure = CommitFailure("journal_commit_unknown")
                release = asyncio.Event()
                with self.assertRaises(RuntimeExecutionInterrupted) as caught:
                    await asyncio.wait_for(deliver(), timeout=5)
                self.assertIs(caught.exception, failure)

    async def test_handled_commit_failure_ends_with_its_callback(self) -> None:
        """回调按时处理了局部中断。下一次调用到期时，只应报告自己的超时。"""
        clock = LogicalClock()

        async def check(finish, cleanup_error=False):
            async with execution_window(1, reason="authorization_timeout"):
                with self.assertRaises(RuntimeExecutionInterrupted):
                    async with execution_window():
                        raise RuntimeExecutionInterrupted("journal_stale_writer")
                self.assertGreater(remaining_execution_seconds(1), 0)
                if not finish:
                    clock.now += 2
                if cleanup_error:
                    raise TimeoutError("service")
                if not finish:
                    await asyncio.Future()

        with clock.drive():
            async with execution_window(10, reason="delivery_timeout"):
                # 未按时退出时，无论正在等待还是清理报错，都要保留已知的写入冲突。
                for cleanup_error in (False, True):
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                        await check(finish=False, cleanup_error=cleanup_error)
                with self.assertRaisesRegex(TimeoutError, "service"):
                    await check(finish=True, cleanup_error=True)
                await check(finish=True)
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                    async with execution_window(1, reason="authorization_timeout"):
                        clock.now += 2
                        await asyncio.Future()

    async def test_overlapping_windows_during_worker_cleanup(self) -> None:
        """等待方式不改变最早的超时原因。工作任务退出时遇到第二个时限，仍只收尾一次。"""
        clock = LogicalClock()

        class Waiting(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                if cancel == "first":
                    owner.cancel("shutdown")
                else:
                    if cancel in ("together", "child_together"):
                        target = caller if cancel == "child_together" else owner
                        asyncio.get_running_loop().call_later(1.0, target.cancel, "shutdown")
                    clock.now += 1.2
                try:
                    await asyncio.Future()
                finally:
                    # 让清理跨过下一次到期，实际的定时器由事件循环处理。
                    if cancel == "child":
                        caller.cancel("shutdown")
                    if cancel == "no_message":
                        # 让到期通知与应用的取消同时在途。不能依靠取消消息才能识别主动取消。
                        await asyncio.sleep(0)
                        caller.cancel()
                    clock.now += 1.2
                    await asyncio.sleep(0)

        async def run():
            nonlocal caller
            async with execution_window(2.0):
                async with execution_window(1.0, reason="authorization_timeout"):
                    if wait == "direct":
                        await runtime.run()
                    elif wait == "task":
                        caller = asyncio.create_task(runtime.run())
                        await caller
                    elif wait == "gather":
                        await asyncio.gather(runtime.run())
                    else:
                        async with asyncio.TaskGroup() as group:
                            group.create_task(runtime.run())

        cases = product(("direct", "task", "gather", "group"), (None, "first", "together"))
        for wait, cancel in (*cases, ("task", "child_together"), ("task", "child"), ("task", "no_message")):
            caller = None
            journal, tools = Journal(snapshot()), Waiting(safe=False)
            runtime = engine(journal, Model(lambda _: turn(call("write", "read"))), tools)
            with self.subTest(wait=wait, cancel=cancel), clock.drive():
                owner = asyncio.create_task(run())
                if cancel:
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await asyncio.wait_for(owner, timeout=5)
                    self.assertEqual(caught.exception.args, () if cancel == "no_message" else ("shutdown",))
                else:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                        await asyncio.wait_for(owner, timeout=5)
                if cancel in ("first", "together", "child_together"):
                    self.assertEqual(journal.events[-1].kind, "tool_started")
                else:
                    self.assertEqual(journal.events[-1].kind, "job_blocked")
                    self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))
                self.assertEqual(tools.calls, ["write"])

    async def test_outer_run_expires_while_a_nested_deadline_is_draining(self) -> None:
        """同一次工具回调先遇到授权超时，清理期间整轮才到期。报告授权超时，两份日志分别收尾。"""
        loop = asyncio.get_running_loop()
        clock = LogicalClock()
        released = asyncio.Event()

        class Waiting(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                clock.now += 1.2
                try:
                    await asyncio.Future()
                finally:
                    clock.now += 1.2
                    await released.wait()

        class Host(Tools):
            async def execute(self, job, request):
                async with execution_window(1.0, reason="authorization_timeout"):
                    await asyncio.create_task(nested.run())

        async def run():
            with bind_execution_budget(ExecutionBudget.after(2.0)):
                await outer.run()

        inner_journal, outer_journal = Journal(snapshot()), Journal(snapshot())
        tools = Waiting(safe=False)
        nested = engine(inner_journal, Model(lambda _: turn(call("inner", "read"))), tools)
        outer = engine(outer_journal, Model(lambda _: turn(call("outer", "read"))), Host(safe=False))
        with clock.drive():
            loop.call_later(2.1, loop.call_soon, released.set)
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                await asyncio.wait_for(run(), timeout=5)
        self.assertEqual(tools.calls, ["inner"])
        for journal in (inner_journal, outer_journal):
            self.assertEqual(journal.events[-1].kind, "job_blocked")
            self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_cancellation_of_a_shielded_run_during_cleanup(self) -> None:
        """上层到期时没有把取消转给内层入口。应用随后直接取消内层，仍须完成已确定的收尾。"""
        clock = LogicalClock()

        class Waiting(Tools):
            async def execute(self, job, request):
                clock.now += 2
                try:
                    await asyncio.Future()
                finally:
                    cleaning.set()
                    await release.wait()

        class Host(Tools):
            async def execute(self, job, request):
                nonlocal owner
                owner = asyncio.create_task(nested.run())
                await asyncio.shield(owner)

        model = Model(lambda _: turn(call("write", "read")))
        for message in (None, "shutdown"):
            owner = None
            inner, outer = Journal(snapshot()), Journal(snapshot())
            nested = engine(inner, model, Waiting(safe=False))
            cleaning, release = asyncio.Event(), asyncio.Event()
            with self.subTest(message=message), clock.drive():
                async with asyncio.timeout(5):
                    with bind_execution_budget(ExecutionBudget.after(1)):
                        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                            await engine(outer, model, Host(safe=False)).run()
                    await cleaning.wait()
                    self.assertEqual(owner.cancelling(), 0)
                    owner.cancel(message)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await owner
                    self.assertTrue(owner.cancelled())
                    self.assertEqual(caught.exception.args, () if message is None else (message,))
                self.assertEqual([e.kind for e in inner.events[-2:]], ["tool_started", "job_blocked"])
                self.assertEqual(read_attempt(inner.events[-1]), read_attempt(inner.events[-2]))

    async def test_shared_deadline_does_not_interrupt_the_nested_commit(self) -> None:
        """两层共用一个期限。外层登记等待稍晚，也不能在内层收尾时再次打断它。"""
        clock = LogicalClock()
        wait = asyncio.wait

        async def delayed_wait(*args, **kwargs):
            # 只有第一次登记跨过一个时钟刻度。两层按相对时间分别计时会导致外层晚到期。
            if clock.now == start:
                clock.now += 0.5
            return await wait(*args, **kwargs)

        class Waiting(Tools):
            async def execute(self, job, request):
                clock.now = start + 2.1
                await asyncio.Future()

        class Saving(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "job_blocked":
                    clock.now = start + 2.6
                    await release.wait()
                await super().save(value, event, expected=expected)

        class Host(Tools):
            async def execute(self, job, request):
                await nested.run()

        inner, outer, release = Saving(snapshot()), Journal(snapshot()), asyncio.Event()
        model = Model(lambda _: turn(call("write", "read")))
        nested = engine(inner, model, Waiting(safe=False))
        with clock.drive(), patch.object(asyncio, "wait", delayed_wait):
            start = clock.now
            loop = asyncio.get_running_loop()
            loop.call_later(2.6, loop.call_soon, release.set)
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                with bind_execution_budget(ExecutionBudget.after(2)):
                    await asyncio.wait_for(engine(outer, model, Host(safe=False)).run(), timeout=5)
        for journal in (inner, outer):
            self.assertEqual([e.kind for e in journal.events[-2:]], ["tool_started", "job_blocked"])
            self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_handled_task_group_error_does_not_end_the_window(self) -> None:
        """局部错误可能发生在工具启动之前或之后。处理完错误，仍要区分到期与应用主动取消。"""
        clock = LogicalClock()

        async def handle_error():
            await handle_group_error()
            self.assertGreater(remaining_execution_seconds(1), 0)

        class Waiting(Tools):
            async def execute(self, job, request):
                started.set()
                await asyncio.Future()

        async def run():
            async with execution_window(1, reason="authorization_timeout"):
                if stage != "active":
                    await handle_error()
                if stage == "callback":
                    clock.now += 1.2
                    await asyncio.Future()
                async with asyncio.TaskGroup() as group:
                    group.create_task(runtime.run())
                    await started.wait()
                    if stage == "active":
                        await handle_error()
                    if cancel:
                        asyncio.current_task().cancel("shutdown")
                    clock.now += 1.2

        cases = product(("before", "active"), (False, True))
        for stage, cancel in (("callback", False), *cases):
            started = asyncio.Event()
            journal = Journal(snapshot())
            runtime = engine(journal, Model(lambda _: turn(call("write", "read"))), Waiting(safe=False))
            with self.subTest(stage=stage, cancel=cancel), clock.drive():
                # subTest 复用测试任务。如果直接取消它，下一组也会看到这次取消。
                task = asyncio.create_task(run())
                if cancel:
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await asyncio.wait_for(task, timeout=5)
                    self.assertEqual(caught.exception.args, ("shutdown",))
                    self.assertEqual(journal.events[-1].kind, "tool_started")
                else:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                        await asyncio.wait_for(task, timeout=5)
                    if stage != "callback":
                        self.assertTrue(started.is_set())
                        self.assertEqual(journal.events[-1].kind, "job_blocked")

    async def test_authorization_cleanup_preserves_cancellation(self) -> None:
        """先取消授权任务或它正在等的查询。清理期间到期，仍传出原始取消，与之前处理过的错误无关。"""
        clock = LogicalClock()

        async def authorize():
            async with execution_window(1, reason="authorization_timeout"):
                if handled:
                    await handle_group_error()
                pending = asyncio.get_running_loop().create_future()
                target = asyncio.current_task() if cancel_task else pending
                target.cancel("shutdown")
                try:
                    await pending
                finally:
                    clock.now += 1.2
                    await asyncio.Future()

        for cancel_task, handled in product((False, True), repeat=2):
            with self.subTest(cancel_task=cancel_task, handled=handled), clock.drive():
                task = asyncio.create_task(authorize())
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await asyncio.wait_for(task, timeout=5)
                self.assertEqual(caught.exception.args, ("shutdown",))

    async def test_authorization_time_includes_waiting_to_start(self) -> None:
        """授权尚在排队时已超过时限，任务开始执行时不能重新获得完整等待时间。"""
        clock = LogicalClock()

        async def unexpected(*args):
            self.fail("已过期，不能再授权或派发")

        with TemporaryDirectory() as directory, clock.drive():
            path = Path(directory) / "calls.db"
            executor = ToolExecutor(path, delivery_timeout_seconds=1)
            asyncio.get_running_loop().call_soon(setattr, clock, "now", clock.now + 2)
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                await executor.execute(scope="orders", key="one", tool="post", arguments={},
                                       authorize=unexpected, invoke=unexpected)
            self.assertFalse(path.exists())

    async def test_authorization_cleanup_is_separate_from_caller_cancellation(self) -> None:
        """授权到期后，清理时处理过的任务组错误不会取消调用方。入口仍能接收应用发来的取消。"""
        clock = LogicalClock()

        async def authorize():
            clock.now += 2
            try:
                await asyncio.Future()
            finally:
                await handle_group_error()
                if cancel:
                    owner.cancel("shutdown")

        async def invoke(_):
            self.fail("授权没有通过")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "calls.db"
            executor = ToolExecutor(path, delivery_timeout_seconds=1)
            for cancel in (False, True):
                with self.subTest(cancel=cancel), clock.drive():
                    owner = asyncio.create_task(executor.execute(scope="orders", key="one", tool="post",
                                                                  arguments={}, authorize=authorize, invoke=invoke))
                    if cancel:
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await owner
                        self.assertEqual(caught.exception.args, ("shutdown",))
                    else:
                        with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                            await owner
                    self.assertEqual(owner.cancelled(), cancel)
                    self.assertFalse(path.exists())

    async def test_authorization_expiry_cannot_claim_an_overlapping_cancellation(self) -> None:
        """授权到期通知已经发出，应用又取消同一次等待。即使只收到第一条消息，也应按取消退出。"""
        clock = LogicalClock()

        async def authorize():
            loop = asyncio.get_running_loop()
            # 两个定时事件同时就绪，应用在到期通知之后、授权协程恢复之前请求取消。
            loop.call_later(1.1, loop.call_soon, owner.cancel, message)
            clock.now += 1.2
            await asyncio.Future()

        async def invoke(_):
            self.fail("授权未完成就调用了工具")

        for message in (None, "shutdown"):
            with self.subTest(message=message), TemporaryDirectory() as directory, clock.drive():
                path = Path(directory) / "calls.db"
                executor = ToolExecutor(path, delivery_timeout_seconds=1)
                owner = asyncio.create_task(executor.execute(scope="orders", key="one", tool="post",
                                                              arguments={}, authorize=authorize, invoke=invoke))
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await asyncio.wait_for(owner, timeout=3)
                self.assertIn(caught.exception.args, ((), (message,)))
                self.assertEqual(owner.cancelling(), 1)
                self.assertFalse(path.exists())

    async def test_window_expiry_and_host_cancellation_during_worker_cleanup(self) -> None:
        """上层到期打断保存时仍须报告存储错误。如果应用也取消本轮，调用方只收到原取消异常。"""
        class Saving(Journal):
            async def save(self, value, event, *, expected):
                if event.kind != "tool_completed":
                    return await super().save(value, event, expected=expected)
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    if cancel:
                        owner.cancel("shutdown")
                    raise OSError("lost confirmation")

        async def run():
            async with execution_window(0.1):
                await runtime.run()

        for cancel in (False, True):
            journal, tools = Saving(snapshot()), Tools(safe=False)
            runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), tools)
            with self.subTest(cancel=cancel):
                async with asyncio.timeout(3):
                    owner = asyncio.create_task(run())
                    if cancel:
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await owner
                        self.assertEqual(caught.exception.args, ("shutdown",))
                        self.assertFalse(getattr(caught.exception, "__notes__", ()))
                    else:
                        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as failure:
                            await owner
                        self.assertIsInstance(failure.exception.__cause__, OSError)
                self.assertEqual((tools.calls, journal.events[-1].kind), (["one"], "tool_started"))

    async def test_cancelling_during_save_preserves_the_original_request(self) -> None:
        """等待回执或阻塞记录时取消，即使日志改报存储错误，也只向应用传播取消。"""
        for stage, translation in product(("tool_completed", "job_blocked"), ("raw", "driver", "wrapped", "other")):
            initial, ready = snapshot(), asyncio.Event()
            saves = []

            async def wait_for_ack():
                ready.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    if translation == "raw":
                        raise
                    if translation == "other":
                        # 驱动关闭连接时也可能取消自己的等待，不能把它当成应用请求。
                        closed = asyncio.get_running_loop().create_future()
                        closed.cancel("connection closed")
                        await closed
                    raise OSError("write cancelled")

            class Saving(Journal):
                async def save(self, value, event, *, expected):
                    if event.kind != stage:
                        return await super().save(value, event, expected=expected)
                    saves.append(event.kind)
                    try:
                        await wait_for_ack()
                    except (OSError, asyncio.CancelledError) as error:
                        if translation in ("wrapped", "other"):
                            raise ConnectionError("storage") from error
                        raise

            journal, tools = Saving(initial), Tools(safe=False)

            def clock():
                if stage == "job_blocked" and tools.calls:
                    return initial.deadline_unix
                return initial.deadline_unix - 60

            runtime = RuntimeEngine(initial, model=Model(lambda _: turn(call("one", "read"))), tools=tools,
                                    journal=journal, authorization=Authorization(), clock=clock)
            with self.subTest(stage=stage, translation=translation):
                async with asyncio.timeout(3):
                    owner = asyncio.create_task(runtime.run())
                    await ready.wait()
                    owner.cancel("shutdown")
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await owner
                    self.assertEqual(caught.exception.args, ("shutdown",))
                    self.assertFalse(getattr(caught.exception, "__notes__", ()))
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                    await runtime.run()
                self.assertEqual((saves, tools.calls), ([stage], ["one"]))
                self.assertEqual(journal.events[-1].kind, "tool_started")

    async def test_repeated_cancellation_keeps_the_same_finalization(self) -> None:
        """收尾正在等锁或提交确认。反复取消不重提原尝试，也不改变入口已经收到的取消。"""
        wall = LogicalClock()

        class Lock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    ready.set()
                return await super().acquire()

        class Late(Tools):
            async def execute(self, job, request):
                if stage == "lock":
                    await runtime._lock.acquire()
                wall.now = journal.value.deadline_unix
                return await super().execute(job, request)

        class Saving(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "job_blocked" and stage != "lock":
                    ready.set()
                    await release.wait()
                await super().save(value, event, expected=expected)
                if event.kind == "job_blocked" and stage == "confirmed":
                    # 驱动已确认提交。取消独立任务不能替换应用的取消异常。
                    asyncio.current_task().cancel("driver")

        for stage, message in product(("lock", "commit", "confirmed"), (None, "shutdown")):
            ready, release = asyncio.Event(), asyncio.Event()
            journal, tools = Saving(snapshot()), Late(safe=False)
            wall.now = journal.value.deadline_unix - 60
            runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), tools)
            runtime.clock, runtime._lock = wall, Lock()
            with self.subTest(stage=stage, message=message):
                async with asyncio.timeout(3):
                    owner = asyncio.create_task(runtime.run())
                    await ready.wait()
                    owner.cancel(message)
                    await asyncio.sleep(0)
                    owner.cancel("again")
                    if stage == "lock":
                        runtime._lock.release()
                    release.set()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await owner
                self.assertTrue(owner.cancelled())
                self.assertEqual(caught.exception.args, () if message is None else (message,))
                self.assertFalse(getattr(caught.exception, "__notes__", ()))
                self.assertEqual((await runtime.run()).jobs[0].reason, "tool_result_unknown")
                self.assertEqual(tools.calls, ["one"])
                self.assertEqual([e.kind for e in journal.events if e.call_ref], ["tool_started", "job_blocked"])
                self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))

    async def test_confirmed_save_after_a_handled_driver_error(self) -> None:
        """日志自行处理的错误不改变收尾期限。保存正常返回后，单独取消保存任务也不能撤回确认。"""
        state, wall = snapshot(), LogicalClock()

        class Late(Tools):
            async def execute(self, job, request):
                wall.now = state.deadline_unix
                return await super().execute(job, request)

        class Saving(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "job_blocked":
                    await handle_group_error()
                    if outcome == "timeout":
                        timer.now = asyncio.get_running_loop().time() + engine_module._FINALIZATION_SECONDS
                        await asyncio.Future()
                await super().save(value, event, expected=expected)
                if event.kind == "job_blocked" and outcome == "cancel_after_save":
                    asyncio.current_task().cancel("driver")

        for outcome in ("confirmed", "cancel_after_save", "timeout"):
            timer, journal = LogicalClock(), Saving(state)
            wall.now = state.deadline_unix - 60
            runtime = RuntimeEngine(state, journal=journal, model=Model(lambda _: turn(call("write", "read"))),
                                    tools=Late(safe=False), authorization=Authorization(), clock=wall)
            with self.subTest(outcome=outcome), timer.drive():
                if outcome == "timeout":
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "deadline_finalization_timeout"):
                        await runtime.run()
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                        await runtime.run()
                else:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                        await runtime.run()
                self.assertEqual(runtime.snapshot, journal.value)
                self.assertEqual(journal.events[-1].kind, "tool_started" if outcome == "timeout" else "job_blocked")

    async def test_deadline_finalization_failure_never_retries_a_stale_snapshot(self) -> None:
        """收尾超时、确认丢失或失去写入权时，都不能在原快照上重新保存。"""
        clock = LogicalClock()

        class Late(Tools):
            async def execute(self, job, request):
                clock.now = initial.deadline_unix
                return await super().execute(job, request)

        class Interrupted(Journal):
            saves = 0

            async def save(self, value, event, *, expected):
                if event.kind != "job_blocked":
                    return await super().save(value, event, expected=expected)
                self.saves += 1
                if mode == "timeout":
                    await asyncio.Future()
                if mode == "conflict":
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)
                raise OSError("lost ack")

        for mode, reason in (("timeout", "deadline_finalization_timeout"), ("lost", "journal_commit_unknown"),
                             ("conflict", "journal_stale_writer")):
            initial = snapshot()
            clock.now = initial.deadline_unix - 60
            journal, tools = Interrupted(initial), Late()
            runtime = RuntimeEngine(initial, model=Model(lambda _: turn(call("one", "read"))), tools=tools,
                                    journal=journal, authorization=Authorization(), clock=clock)
            with self.subTest(mode=mode), patch.object(engine_module, "_FINALIZATION_SECONDS", 0.05):
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                    await asyncio.wait_for(runtime.run(), timeout=2)
                retry_error = reason if mode == "conflict" else "journal_commit_unknown"
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, retry_error):
                    await runtime.run()
                self.assertEqual((journal.saves, tools.calls), (1, ["one"]))
                self.assertEqual(journal.events[-1].kind, "job_blocked" if mode == "lost" else "tool_started")
                self.assertIsNone(runtime.snapshot.jobs[0].blocked_call)
                self.assertEqual(journal.value.jobs[0].pending_call, runtime.snapshot.jobs[0].pending_call)

    async def test_cancelled_finalization_wait_preserves_commit_and_conflict(self) -> None:
        """日志内部的等待被取消，应用并未取消本轮。已知的写入冲突和收尾提交不明都要传出。"""
        wall = LogicalClock()

        class Conflict(Tools):
            async def execute(self, job, request):
                wall.now = initial.deadline_unix
                raise RuntimeExecutionInterrupted("journal_stale_writer")

        class Interrupted(Journal):
            async def save(self, value, event, *, expected):
                if event.kind != "job_blocked" or committed:
                    await super().save(value, event, expected=expected)
                if event.kind == "job_blocked":
                    confirmation = asyncio.get_running_loop().create_future()
                    confirmation.cancel("storage")
                    await confirmation

        for committed in (False, True):
            initial = snapshot()
            wall.now = initial.deadline_unix - 60
            journal = Interrupted(initial)
            runtime = RuntimeEngine(initial, model=Model(lambda _: turn(call("write", "read"))), journal=journal,
                                    tools=Conflict(safe=False), authorization=Authorization(), clock=wall)
            with self.subTest(committed=committed):
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
                    await runtime.run()
                self.assertIsInstance(caught.exception.__cause__, asyncio.CancelledError)
                self.assertIn("journal_stale_writer", caught.exception.__notes__)
                self.assertEqual(journal.events[-1].kind, "job_blocked" if committed else "tool_started")
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown"):
                    await runtime.run()

    async def test_finalization_includes_time_queued_after_worker_exit(self) -> None:
        """工作任务退出后，入口排队也占用收尾时间。剩余时间耗尽后不能再开始保存。"""
        clock = LogicalClock()

        class Late(Tools):
            async def execute(self, job, request):
                clock.now += 2
                asyncio.current_task().add_done_callback(lambda _: setattr(clock, "now", clock.now + delay))
                return await super().execute(job, request)

        class Store(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "job_blocked":
                    remaining.append(remaining_execution_seconds(10))
                await super().save(value, event, expected=expected)

        for delay in (0.25, 1.25):
            journal, tools, remaining = Store(snapshot()), Late(safe=False), []
            runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), tools)
            with self.subTest(delay=delay), clock.drive(), bind_execution_budget(ExecutionBudget.after(1)):
                if delay < 1:
                    with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                        await runtime.run()
                    self.assertEqual(remaining, [1 - delay])
                    self.assertEqual(read_attempt(journal.events[-1]), read_attempt(journal.events[-2]))
                else:
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "deadline_finalization_timeout"):
                        await runtime.run()
                    self.assertEqual(remaining, [])
                    self.assertEqual(journal.events[-1].kind, "tool_started")
                self.assertEqual(tools.calls, ["one"])

    async def test_last_synchronous_save_can_finish_after_the_finalization_deadline(self) -> None:
        """同步写入不让出事件循环。即使最后一笔提交已确认，也应报告超时并保留新快照。"""
        class Slow(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "job_blocked":
                    now.return_value = now() + engine_module._FINALIZATION_SECONDS

        initial = snapshot()
        journal, tools = Slow(initial), Tools()
        runtime = RuntimeEngine(initial, model=Model(lambda _: turn(call("one", "read"))), tools=tools,
                                journal=journal, authorization=Authorization(),
                                clock=lambda: initial.deadline_unix if tools.calls else initial.deadline_unix - 60)
        loop = asyncio.get_running_loop()
        with patch.object(loop, "time", wraps=loop.time) as now:
            with self.assertRaisesRegex(RuntimeExecutionInterrupted, "deadline_finalization_timeout"):
                await runtime.run()
        self.assertEqual(runtime.snapshot, journal.value)
        self.assertEqual([e.kind for e in journal.events[-2:]], ["tool_started", "job_blocked"])

    async def test_child_deadline_interrupts_both_waiting_and_independent_parents(self) -> None:
        """子任务先到期时，父任务可能在等待它，也可能还在等模型。两种情况下都要保存子任务的事件。"""
        for waiting, lost in product((True, False), repeat=2):
            with self.subTest(waiting=waiting, lost=lost):
                await self.check_child_deadline(waiting, lost)

    async def check_child_deadline(self, waiting: bool, lost: bool) -> None:
        """等父任务开始指定的等待后，再让子任务先发现整轮已经到期。"""
        marker, clock, initial = asyncio.Event(), LogicalClock(), snapshot()
        clock.now = initial.deadline_unix - 60

        class Waiting(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "tool_started" and event.call_ref == "wait":
                    marker.set()

        class Late(Tools):
            async def execute(self, job, request):
                await marker.wait()
                clock.now = initial.deadline_unix
                result = await super().execute(job, request)
                if lost:
                    raise ConnectionError("reply lost")
                return result

        class Parent(Model):
            async def generate_turn(self, request):
                if request.trace_id != initial.root_ref:
                    return turn(call("write", "read"))
                if request.messages[-1].role is MessageRole.USER:
                    return self.produce(request)
                if waiting:
                    ref = json.loads(request.messages[-1].content_text)["job_ref"]
                    return turn(call("wait", "agent.wait", {"job_ref": ref}))
                marker.set()
                await asyncio.Future()

        journal, tools = Waiting(initial), Late(safe=False)
        model = Parent(lambda _: turn(call("child", "agent.delegate", {"goal": "核实", "role": "reader"})))
        runtime = RuntimeEngine(initial, model=model, tools=tools, journal=journal,
                                authorization=Authorization(), clock=clock)
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await asyncio.wait_for(runtime.run(), timeout=2)
        self.assertEqual(tools.calls, ["write"])
        self.assertEqual(journal.value.jobs[0].model_inflight, not waiting)
        blocked = [e for e in journal.events if e.kind == "job_blocked"]
        self.assertEqual([e.call_ref for e in blocked], ["write", "wait"] if waiting else ["write"])
        for event in blocked:
            self.assertEqual(read_attempt(event).attempt_ref, journal.value.job(event.job_ref).blocked_call.attempt_ref)

    async def test_cancellation_during_nested_authorization_prevents_dispatch(self) -> None:
        """授权先就绪也不能越过 run 的取消请求。独立取消子任务时，仍要检查取消是否传到调用方。"""
        for grouped, stop in product((False, True), ("owner", "owner_ready", "child", "caller", "stale")):
            ready, release = asyncio.Event(), asyncio.Event()
            inner, tools = Journal(snapshot()), Tools(safe=False)
            child = asyncio.get_running_loop().create_future()

            class Outer(Journal):
                async def save(self, value, event, *, expected):
                    if stop == "stale" and event.kind == "tool_completed" and event.call_ref == "child":
                        asyncio.get_running_loop().call_soon(release.set)
                        raise RuntimeExecutionInterrupted("journal_stale_writer")
                    await super().save(value, event, expected=expected)

            class Access:
                async def check(self, job):
                    if inner.events and inner.events[-1].kind == "tool_started":
                        ready.set()
                        await release.wait()

            class Host(Tools):
                async def execute(self, job, request):
                    if job.parent_ref:
                        child.set_result(asyncio.current_task())
                        if stop == "stale":
                            await ready.wait()
                            return ToolResult("done")
                        if stop != "caller":
                            await asyncio.Future()
                    elif stop == "caller":
                        # 让子任务发起嵌套写入，根任务只等待本轮结束。
                        await asyncio.Future()
                    await run_nested(nested, grouped)

            model = Model(lambda _: turn(call("write", "read")))
            nested = RuntimeEngine(inner.value, model=model, journal=inner, tools=tools, authorization=Access())
            outer = Outer(snapshot())
            runtime = engine(outer, parallel_reads(outer.value.root_ref), Host(safe=False))
            with self.subTest(grouped=grouped, stop=stop):
                async with asyncio.timeout(3):
                    owner = asyncio.create_task(runtime.run())
                    await ready.wait()
                    worker = await child
                    if stop == "stale":
                        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                            await owner
                    elif stop == "owner_ready" or (stop == "caller" and not grouped):
                        # 直接等待时，子任务本身就是内层 run 的调用者。任务组则有独立的调用者。
                        release.set()
                        (owner if stop == "owner_ready" else worker).cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await owner
                    else:
                        (owner if stop == "owner" else worker).cancel()
                        asyncio.get_running_loop().call_soon(release.set)
                        with self.assertRaises(asyncio.CancelledError):
                            await owner
                self.assertEqual(tools.calls, [])
                self.assertEqual(inner.events[-1].kind, "tool_started")
                self.assertIs(inner.value.jobs[0].status, JobStatus.RUNNING)

    async def test_handled_task_group_failure_does_not_cancel_an_active_or_new_call(self) -> None:
        """已处理的局部异常既不能打断另一项正在授权的操作，也不能阻止下一次正常调用。"""
        async def fail():
            raise ValueError("invalid input")

        class Access:
            async def check(self, job):
                if inner.events and inner.events[-1].kind == "tool_started":
                    ready.set()
                    await release.wait()

        class Host(Tools):
            async def execute(self, job, request):
                async with execution_window(2), asyncio.TaskGroup() as tasks:
                    if in_flight:
                        tasks.create_task(nested.run())
                        await ready.wait()
                    try:
                        async with asyncio.TaskGroup() as group:
                            group.create_task(fail())
                    except* ValueError:
                        pass
                    release.set()
                    if not in_flight:
                        await nested.run()
                return ToolResult("done", outcome=JobStatus.COMPLETED, outcome_json="{}")

        plan = Model(lambda request: turn(answer="完成") if request.messages[-1].role is MessageRole.TOOL
                     else turn(call("inner", "read")))
        for in_flight in (False, True):
            ready, release = asyncio.Event(), asyncio.Event()
            inner, tools = Journal(snapshot()), Tools(safe=False)
            nested = RuntimeEngine(inner.value, model=plan, journal=inner, tools=tools, authorization=Access())
            outer = engine(Journal(snapshot()), Model(lambda _: turn(call("outer", "read"))), Host(safe=False))
            with self.subTest(in_flight=in_flight):
                await asyncio.wait_for(outer.run(), timeout=3)
                self.assertEqual(tools.calls, ["inner"])
                self.assertIs(inner.value.jobs[0].status, JobStatus.COMPLETED)

    async def test_handled_inner_commit_failure_does_not_affect_a_later_outer_conflict(self) -> None:
        """外层处理过的内层日志异常不属于稍后发生的另一次中断。"""
        class Inner(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "tool_completed":
                    raise OSError("lost ack")

        class Outer(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "tool_completed":
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)

        class Host(Tools):
            async def execute(self, job, request):
                try:
                    await nested.run()
                except RuntimeExecutionInterrupted as error:
                    if str(error) != "journal_commit_unknown":
                        raise
                return ToolResult("handled", outcome=JobStatus.COMPLETED, outcome_json="{}")

        plan = Model(lambda _: turn(call("write", "read")))
        for conflict in (False, True):
            journal = Outer(snapshot()) if conflict else Journal(snapshot())
            inner = Inner(snapshot())
            nested = engine(inner, plan, Tools(safe=False))
            runtime = engine(journal, plan, Host(safe=False))
            if conflict:
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer") as caught:
                    await runtime.run()
                self.assertFalse(getattr(caught.exception, "__notes__", ()))
            else:
                self.assertIs((await runtime.run()).jobs[0].status, JobStatus.COMPLETED)
            self.assertEqual(inner.events[-1].kind, "tool_completed")

    async def test_closed_branch_save_does_not_affect_a_later_root_failure(self) -> None:
        """分支关闭后，根任务可以立即继续。即使嵌套调用尚在退出，也只报告根任务自己的错误。"""
        tree = three_generations()
        root, parent, leaf = tree.jobs

        class DelayedAck(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "tool_completed":
                    saving.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        if not wait_for_exit:
                            # 回执已落盘，等待确认被分支关闭打断。此时根任务就能开始下一步。
                            resume.set()
                        if translated:
                            raise OSError("lost ack")
                        raise

        class Host(Tools):
            async def execute(self, job, request):
                try:
                    await nested.run()
                finally:
                    if expiry_clock is not None:
                        expiry_clock.now += 2
                    resume.set()

        class Monitor(Tools):
            async def execute(self, job, request):
                # 已关闭的分支退出时，中间这轮也到期了。外层仍可处理超时，独立报告自己的错误。
                try:
                    with bind_execution_budget(ExecutionBudget.after(1)):
                        await delegated.run()
                except RuntimeBudgetExhausted:
                    raise ConnectionError("monitor")

        class Plan(Model):
            async def generate_turn(self, request):
                if request.trace_id == leaf.job_ref:
                    return turn(call("leaf", "read"))
                if request.trace_id == parent.job_ref:
                    await saving.wait()
                    return turn(answer="结束子分支")
                await resume.wait()
                if conflict:
                    return turn(answer="根任务完成")
                raise ConnectionError("transport")

        class Outer(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == "model_completed" and event.job_ref == root.job_ref:
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)

        expiry_clock = None
        for wait_for_exit, translated, conflict in product((False, True), repeat=3):
            saving, resume = asyncio.Event(), asyncio.Event()
            inner, outer = DelayedAck(snapshot()), Outer(tree)
            nested = engine(inner, Model(lambda _: turn(call("inner", "read"))), Tools(safe=False))
            runtime = engine(outer, Plan(lambda _: turn()), Host(safe=False))
            expected = ((RuntimeExecutionInterrupted, "journal_stale_writer") if conflict
                        else (ConnectionError, "transport"))
            with self.subTest(wait_for_exit=wait_for_exit, translated=translated, conflict=conflict):
                with self.assertRaisesRegex(*expected) as caught:
                    await asyncio.wait_for(runtime.run(), timeout=3)
                self.assertFalse(getattr(caught.exception, "__notes__", ()))
                self.assertEqual(inner.value.jobs[0].calls[0].result.content_text, "结果 inner")
                self.assertIs(outer.value.job(leaf.job_ref).status, JobStatus.BLOCKED)

        # 再包一层执行器。中间层到期不应把已关闭分支的中断带给外层。
        expiry_clock = LogicalClock()
        wait_for_exit, translated, conflict = True, True, False
        saving, resume = asyncio.Event(), asyncio.Event()
        nested = engine(DelayedAck(snapshot()), Model(lambda _: turn(call("inner", "read"))), Tools(safe=False))
        delegated = engine(Journal(tree), Plan(lambda _: turn()), Host(safe=False))
        monitor = engine(Journal(snapshot()), Model(lambda _: turn(call("outer", "read"))), Monitor())
        with expiry_clock.drive(), self.assertRaisesRegex(ConnectionError, "monitor"):
            await asyncio.wait_for(monitor.run(), timeout=5)

    async def test_closed_branch_stops_nested_dispatch_even_after_exit(self) -> None:
        """中间任务结束时已关闭孙任务。无论根任务是否已经退出，迟到的授权都不能再放行写入。"""
        for mode in ("direct", "group", "after_exit"):
            ready, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
            independent = None
            tree = three_generations()
            root, parent, leaf = tree.jobs
            inner, tools = Journal(snapshot()), Tools(safe=False)

            class Access:
                async def check(self, job):
                    if inner.events and inner.events[-1].kind == "tool_started":
                        ready.set()
                        await release.wait()

            class Outer(Journal):
                async def save(self, value, event, *, expected):
                    await super().save(value, event, expected=expected)
                    if mode != "after_exit" and value.job(parent.job_ref).status is JobStatus.COMPLETED:
                        release.set()

            class Plan(Model):
                async def generate_turn(self, request):
                    if request.trace_id == leaf.job_ref:
                        return turn(call("nested", "read"))
                    await (ready if request.trace_id == parent.job_ref else stopped).wait()
                    return turn(answer="完成")

            class Host(Tools):
                async def execute(self, job, request):
                    nonlocal independent
                    try:
                        if mode == "after_exit":
                            independent = asyncio.create_task(nested.run())
                            await asyncio.Future()
                        await run_nested(nested, mode == "group")
                    finally:
                        stopped.set()

            model = Model(lambda _: turn(call("write", "read")))
            nested = RuntimeEngine(inner.value, model=model, journal=inner, tools=tools, authorization=Access())
            runtime = engine(Outer(tree), Plan(lambda _: turn()), Host(safe=False))
            with self.subTest(mode=mode):
                result = await asyncio.wait_for(runtime.run(), timeout=3)
                if mode == "after_exit":
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(independent, timeout=3)
                self.assertIs(result.job(root.job_ref).status, JobStatus.COMPLETED)
                self.assertIs(result.job(parent.job_ref).status, JobStatus.COMPLETED)
                self.assertIsNotNone(result.job(leaf.job_ref).blocked_call)
                self.assertEqual(tools.calls, [])
                self.assertEqual(inner.events[-1].kind, "tool_started")

    async def test_late_verification_cannot_restart_a_write_during_shutdown(self) -> None:
        """外层停止后不采纳迟到的核实结果。沿用原身份恢复时，仍应从核实开始。"""
        for stop, evidence in product(("deadline", "cancel", "stale", "after_exit"), (None, "saved", NotApplied())):
            with self.subTest(stop=stop, evidence=evidence):
                await self.check_late_verification(stop, evidence)

    async def check_late_verification(self, stop: str, evidence: str | NotApplied | None) -> None:
        """让核实在授权后开始，等上层已停止才返回。"""
        class Outer(Journal):
            async def save(self, value, event, *, expected):
                if stop == "stale" and event.kind == "tool_completed" and event.call_ref == "child":
                    raise RuntimeExecutionInterrupted("journal_stale_writer")
                await super().save(value, event, expected=expected)

        with TemporaryDirectory() as directory:
            executor = ToolExecutor(Path(directory) / "calls.db")
            calls = []

            async def write(reference):
                calls.append(reference)
                if len(calls) == 1:
                    raise ConnectionError("lost reply")
                return "ok"

            async def execute(reconcile=None):
                return await executor.execute(scope="tenant", key="post", tool="write", arguments={},
                                              invoke=write, reconcile=reconcile)

            with self.assertRaises(ConnectionError):
                await execute()
            with self.assertRaises(ToolOutcomeUnknown):
                await execute()

            journal, wall = Outer(snapshot()), LogicalClock()
            wall.now = journal.value.deadline_unix - 60
            ready, release = asyncio.Event(), asyncio.Event()
            independent = None

            async def verify(reference):
                ready.set()
                await release.wait()
                return evidence

            class Host(Tools):
                async def execute(self, job, request):
                    nonlocal independent
                    if job.parent_ref:
                        await ready.wait()
                        if stop == "deadline":
                            wall.now = journal.value.deadline_unix
                            return ToolResult("late")
                        if stop == "stale":
                            return ToolResult("done")
                        owner.cancel()
                        await asyncio.Future()
                    if stop == "after_exit":
                        independent = asyncio.create_task(execute(verify))
                        await asyncio.Future()
                    # 清理时等待已启动的查询结束，取消仍然向外传播。
                    async with asyncio.TaskGroup() as group:
                        task = group.create_task(execute(verify))
                        try:
                            await asyncio.Future()
                        finally:
                            release.set()
                            await task

            runtime = RuntimeEngine(journal.value, model=parallel_reads(journal.value.root_ref), tools=Host(safe=False),
                                    journal=journal, authorization=Authorization(), clock=wall)
            owner = asyncio.create_task(runtime.run())
            if stop == "deadline":
                with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                    await asyncio.wait_for(owner, timeout=3)
            elif stop == "stale":
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_stale_writer"):
                    await asyncio.wait_for(owner, timeout=3)
            else:
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(owner, timeout=3)
            if independent is not None:
                # 这次核实继承的取消信号在调用方退出后仍然有效。
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(independent, timeout=3)
            self.assertEqual(len(calls), 1)
            original = calls[0]
            with self.assertRaises(ToolOutcomeUnknown):
                await execute()
            evidence = NotApplied()
            self.assertEqual(await execute(verify), "ok")
            self.assertEqual(calls, [original, original])

    async def test_concurrent_interruption_order_does_not_hide_an_unknown_commit(self) -> None:
        """业务回执未知和日志提交不明同时发生时，应用必须先知道要重读日志。"""
        for reverse, reason in product((False, True), ("journal_commit_unknown", "deadline_finalization_timeout",
                                                       "journal_stale_writer")):
            journal, wall = Journal(snapshot()), LogicalClock()
            wall.now = journal.value.deadline_unix - 60
            failure = RuntimeExecutionInterrupted(reason)
            errors = [ToolOutcomeUnknown("other"), ExceptionGroup("save", [failure])]

            class Host(Tools):
                async def execute(self, job, request):
                    wall.now = journal.value.deadline_unix
                    raise ExceptionGroup("parallel", errors[::-1] if reverse else errors)

            runtime = RuntimeEngine(journal.value, model=Model(lambda _: turn(call("parent", "read"))),
                                    tools=Host(safe=False), journal=journal, authorization=Authorization(), clock=wall)
            with self.subTest(reverse=reverse, reason=reason):
                with self.assertRaises(RuntimeExecutionInterrupted) as caught:
                    await runtime.run()
                self.assertIs(caught.exception, failure)
                self.assertEqual(journal.events[-1].kind, "job_blocked")

        # 另一个任务先结束时，任务组可能在收到提交异常之前就取消内层执行器。
        await self.check_nested_commit(True, True, "sibling")

    async def test_active_caller_receives_the_original_exception_group(self) -> None:
        """只继承时限且没有其他中断时，保留应用的异常组，交给调用方自行处理。"""
        failure = RuntimeExecutionInterrupted("journal_commit_unknown")
        errors = ExceptionGroup("parallel", [ToolOutcomeUnknown("other"), failure])

        class Host(Tools):
            async def execute(self, job, request):
                raise errors

        runtime = engine(Journal(snapshot()), Model(lambda _: turn(call("parent", "read"))), Host(safe=False))
        with bind_execution_budget(ExecutionBudget.after(60)), self.assertRaises(ExceptionGroup) as caught:
            await runtime.run()
        self.assertIs(caught.exception, errors)
        self.assertFalse(getattr(failure, "__notes__", ()))

    async def test_concurrent_journal_failures_preserve_both_recovery_actions(self) -> None:
        """一棵任务树丢失提交确认，另一棵失去写入权。调用方既要重读日志，也要交还执行权。"""
        for inner_lost, inner_first, grouped, expired in product((False, True), repeat=4):
            with self.subTest(inner_lost=inner_lost, inner_first=inner_first, grouped=grouped, expired=expired):
                await self.check_concurrent_journals(inner_lost, inner_first, grouped, expired)

        # 事务已生效，但外层失去写入权时直接取消了等待，内层日志来不及抛出存储异常。
        for grouped, expired in product((False, True), repeat=2):
            with self.subTest(cancel_ack=True, grouped=grouped, expired=expired):
                await self.check_concurrent_journals(True, False, grouped, expired, cancel_ack=True)

    async def check_concurrent_journals(self, inner_lost: bool, inner_first: bool, grouped: bool, expired: bool,
                                        *, cancel_ack: bool = False) -> None:
        ready, saving, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        wall = LogicalClock()

        class Interrupted(Journal):
            async def save(self, value, event, *, expected):
                if event.kind != "tool_completed" or event.call_ref == "delegate":
                    return await super().save(value, event, expected=expected)
                if self is lost:
                    await super().save(value, event, expected=expected)
                # 先让两笔提交都进入日志，再按指定顺序报告中断。
                if self is inner:
                    ready.set()
                if self is first:
                    await saving.wait()
                    if expired:
                        wall.now = value.deadline_unix
                    if not cancel_ack:
                        release.set()
                else:
                    saving.set()
                    await release.wait()
                if self is lost:
                    raise OSError("lost ack")
                raise RuntimeExecutionInterrupted("journal_stale_writer")

        class Host(Tools):
            async def execute(self, job, request):
                if job.parent_ref:
                    await ready.wait()
                    return ToolResult("done")
                await run_nested(nested, grouped)

        outer, inner = Interrupted(snapshot()), Interrupted(RuntimeConfiguration().start("inner", "写入"))
        lost, stale = (inner, outer) if inner_lost else (outer, inner)
        first = inner if inner_first else outer
        wall.now = outer.value.deadline_unix - 60
        nested = engine(inner, Model(lambda _: turn(call("write", "read"))), Tools(safe=False))
        runtime = RuntimeEngine(outer.value, model=parallel_reads(outer.value.root_ref), tools=Host(safe=False),
                                journal=outer, authorization=Authorization(), clock=wall)
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
            await asyncio.wait_for(runtime.run(), timeout=3)
        self.assertIn("journal_stale_writer", getattr(caught.exception, "__notes__", ()))
        self.assertEqual(lost.events[-1].kind, "tool_completed")
        self.assertEqual(stale.events[-1].kind, "tool_started")

    async def test_nested_commit_failure_at_deadline(self) -> None:
        """内层保存回执时外层到期。无论事务是否已生效，丢失的确认都要报告给应用。"""
        for committed, grouped in product((False, True), repeat=2):
            with self.subTest(committed=committed, grouped=grouped):
                await self.check_nested_commit(committed, grouped)

    async def test_nested_commit_failure_survives_outer_save_timeout(self) -> None:
        """两项操作都需要重读日志。外层保存阻塞状态超时，不应覆盖内层丢失的提交确认。"""
        for grouped in (False, True):
            with self.subTest(grouped=grouped), patch.object(engine_module, "_FINALIZATION_SECONDS", 0.05):
                await self.check_nested_commit(True, grouped, "timeout")

    async def test_nested_commit_failure_during_authorization_after_registration(self) -> None:
        """登记后检查权限时，内层操作丢失了提交确认。即使外层来不及补记未派发，也要报告这个中断。"""
        for stage, grouped in product(("model_started", "tool_started"), (False, True)):
            with self.subTest(stage=stage, grouped=grouped):
                await self.check_nested_commit(True, grouped, stage)

    async def check_nested_commit(self, committed: bool, grouped: bool, stage: str = "invoke") -> None:
        class Outer(Journal):
            async def save(self, value, event, *, expected):
                if stage == "timeout" and event.kind == "job_blocked":
                    await asyncio.Future()
                await super().save(value, event, expected=expected)

        outer, wall = Outer(snapshot()), LogicalClock()
        wall.now = outer.value.deadline_unix - 60
        lost = asyncio.Event()

        class LostAck(Journal):
            async def save(self, value, event, *, expected):
                if event.kind != "tool_completed":
                    return await super().save(value, event, expected=expected)
                if committed:
                    await super().save(value, event, expected=expected)
                wall.now = outer.value.deadline_unix
                lost.set()
                raise OSError("lost ack")

        journal, tools = LostAck(RuntimeConfiguration().start("inner", "写入")), Tools(safe=False)
        nested = engine(journal, Model(lambda _: turn(call("write", "read"))), tools)

        class Access:
            async def check(self, job):
                if outer.events and outer.events[-1].kind == stage:
                    await run_nested(nested, grouped)

        async def sibling():
            await lost.wait()
            raise ToolOutcomeUnknown("other")

        class Host(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                if stage == "sibling":
                    async with asyncio.TaskGroup() as group:
                        group.create_task(sibling())
                        group.create_task(nested.run())
                else:
                    await run_nested(nested, grouped)

        host, model = Host(safe=False), Model(lambda _: turn(call("parent", "read")))
        runtime = RuntimeEngine(outer.value, model=model, journal=outer, tools=host, authorization=Access(), clock=wall)
        with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_commit_unknown") as caught:
            await asyncio.wait_for(runtime.run(), timeout=3)
        self.assertEqual(tools.calls, ["write"])
        self.assertEqual(journal.events[-1].kind, "tool_completed" if committed else "tool_started")
        self.assertEqual(host.calls, [] if stage in ("model_started", "tool_started") else ["parent"])
        if stage == "timeout":
            self.assertEqual(outer.events[-1].kind, "tool_started")
            self.assertIn("deadline_finalization_timeout", caught.exception.__notes__)
        elif stage == "model_started":
            self.assertEqual(outer.events[-1].kind, "model_started")
            self.assertEqual(model.requests, [])
        else:
            self.assertEqual(outer.events[-1].kind, "job_blocked")
            self.assertEqual(read_attempt(outer.events[-1]), read_attempt(outer.events[-2]))

    async def test_child_deadline_reaches_nested_execution_and_commit(self) -> None:
        """子任务先发现到期。嵌套执行器可能还在等工具，也可能已经开始保存阻塞状态。"""
        # 先让一笔调用因回执缺失而阻塞。核实它时，中间的等待也受原期限约束。
        pending = Journal(snapshot())
        model = Model(lambda _: turn(call("original", "read")))
        prior = Tools(safe=False, interrupt="original")
        with self.assertRaises(asyncio.CancelledError):
            await engine(pending, model, prior).run()
        blocked = await engine(pending, model, prior).run()
        stages = ("invoke", "retry_safe", "before_commit", "after_commit", "cancel")
        for stage, grouped, lookup in product(stages, (False, True), (None, pending)):
            with self.subTest(stage=stage, grouped=grouped, lookup=lookup is not None):
                await asyncio.wait_for(self.check_nested_deadline(stage, grouped, lookup), timeout=3)
                self.assertEqual(pending.value, blocked)
        self.assertEqual(prior.calls, ["original"])

    async def check_nested_deadline(self, stage: str, grouped: bool, lookup: Journal | None) -> None:
        ready, wall, inner_clock = asyncio.Event(), LogicalClock(), LogicalClock()
        outer = Journal(snapshot())
        inner = RuntimeConfiguration().start("inner", "写入")
        # 外层时钟先跳到截止时间。内层原本可等待的时间较短，此时却仍有余量。
        wall.now = outer.value.deadline_unix - 60
        inner_clock.now = inner.deadline_unix - 30
        invoking = stage in ("invoke", "retry_safe", "cancel")

        class DelayedJournal(Journal):
            async def save(self, value, event, *, expected):
                if event.kind != "job_blocked" or invoking:
                    return await super().save(value, event, expected=expected)
                if stage == "after_commit":
                    await super().save(value, event, expected=expected)
                ready.set()
                await asyncio.Future()

        class Write(Tools):
            async def execute(self, job, request):
                result = await super().execute(job, request)
                if invoking:
                    ready.set()
                    await asyncio.Future()
                inner_clock.now = inner.deadline_unix
                return result

        journal, tools = DelayedJournal(inner), Write(safe=stage == "retry_safe")
        nested = RuntimeEngine(inner, model=Model(lambda _: turn(call("write", "read"))), tools=tools,
                               journal=journal, authorization=Authorization(), clock=inner_clock)

        async def verify(record):
            await run_nested(nested, grouped)

        class Host(Tools):
            async def execute(self, job, request):
                if job.parent_ref:
                    await ready.wait()
                    if stage == "cancel":
                        owner.cancel()
                        await asyncio.Future()
                    wall.now = outer.value.deadline_unix
                    return ToolResult("late")
                if lookup is None:
                    return await run_nested(nested, grouped)
                job = lookup.value.jobs[0]
                await reconcile_call(lookup.value, job_ref=job.job_ref, attempt_ref=job.blocked_call.attempt_ref,
                                     verify=verify, journal=lookup, authorization=Authorization())

        runtime = RuntimeEngine(outer.value, model=parallel_reads(outer.value.root_ref), tools=Host(safe=False),
                                journal=outer, authorization=Authorization(), clock=wall)
        owner = asyncio.create_task(runtime.run())
        if stage == "cancel":
            with self.assertRaises(asyncio.CancelledError):
                await owner
            self.assertTrue(owner.cancelled())
            expected = []
        else:
            failure = ((RuntimeBudgetExhausted, "deadline_exhausted") if invoking
                       else (RuntimeExecutionInterrupted, "journal_commit_unknown"))
            with self.assertRaisesRegex(*failure):
                await owner
            expected = ["child", "parent"]
        self.assertEqual([e.call_ref for e in outer.events if e.kind == "job_blocked"], expected)
        self.assertEqual(tools.calls, ["write"])
        self.assertEqual(journal.value.tool_calls, 1)
        started = next(e for e in journal.events if e.kind == "tool_started")
        if stage in ("before_commit", "retry_safe", "cancel"):
            self.assertIs(journal.events[-1], started)
            self.assertIs(journal.value.jobs[0].status, JobStatus.RUNNING)
        else:
            self.assertEqual(journal.events[-1].kind, "job_blocked")
            self.assertEqual(read_attempt(journal.events[-1]), read_attempt(started))
            self.assertEqual(journal.value.jobs[0].blocked_call.attempt_ref, read_attempt(started).attempt_ref)

    async def test_blocking_parent_records_the_retryable_child_before_closing_it(self) -> None:
        """父任务的写入须先核实。即使子任务只读，随父任务阻塞时也要留下自己的尝试标识。"""
        clock, journal = LogicalClock(), Journal(snapshot())
        budget = ExecutionBudget(clock.now + 30)
        started = asyncio.Barrier(2)
        write = define_tool(tool_ref="write", description="写入", parameters={"type": "object"},
                            operations=(ToolOperation("execute"),))

        class Pending(Tools):
            async def execute(self, job, request):
                self.calls.append(request.call_ref)
                await started.wait()
                clock.now = budget.deadline
                raise ConnectionError("reply lost")

        def respond(request):
            if request.trace_id != journal.value.root_ref:
                return turn(call("child", "read"))
            return turn(call("delegate", "agent.delegate", {"goal": "读取", "role": "reader"}),
                        call("parent", "write"))

        tools = Pending(write)
        with patch("dawnray_runtime.execution_budget.monotonic", clock), bind_execution_budget(budget):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
                await asyncio.wait_for(engine(journal, Model(respond), tools).run(), timeout=2)
        self.assertCountEqual(tools.calls, ["parent", "child"])
        parent, child = journal.value.jobs
        self.assertTrue(child.blocked_call.retry_safe)
        blocked = [e for e in journal.events if e.kind == "job_blocked"]
        self.assertEqual([read_attempt(e).attempt_ref for e in blocked],
                         [child.blocked_call.attempt_ref, parent.blocked_call.attempt_ref])

    async def test_deadline_rechecks_the_attempt_after_waiting_for_the_lock(self) -> None:
        """等待锁时可能已有回执或新的尝试。原尝试不再待核实时，收尾不能覆盖最新进度。"""
        for change in ("receipt", "retry", "locked"):
            tools, journal = Tools(interrupt="one"), Journal(snapshot())
            runtime = engine(journal, Model(lambda _: turn(call("one", "read"))), tools)
            with self.subTest(change=change), self.assertRaises(asyncio.CancelledError):
                await runtime.run()
            runtime.clock = lambda: journal.value.deadline_unix
            job = journal.value.jobs[0]
            record = job.pending_call
            async with runtime._lock:
                if change == "locked":
                    # 锁占用了整个收尾时限。没有开始保存，不能报告提交不明。
                    with self.assertRaisesRegex(RuntimeExecutionInterrupted, "deadline_finalization_timeout"):
                        await runtime._save_blocked({job.job_ref: record}, ExecutionBudget.after(0.05))
                    self.assertEqual(journal.events[-1].kind, "tool_started")
                    continue
                finishing = asyncio.create_task(
                    runtime._save_blocked({job.job_ref: record}, ExecutionBudget.after(1))
                )
                await asyncio.sleep(0)
                self.assertFalse(finishing.done())
                if change == "receipt":
                    latest = replace(record, result=ToolResult("on time"))
                    kind = engine_module.ToolEventKind.COMPLETED
                else:
                    latest = replace(record, attempts=record.attempts + 1)
                    kind = engine_module.ToolEventKind.STARTED
                updated = engine_module.replace_call(job, previous=record, updated=latest)
                proposed = replace(journal.value, jobs=(updated,), tool_calls=latest.attempts)
                await runtime._commit(proposed, engine_module.tool_event(kind, job.job_ref, latest))
            await finishing
            self.assertEqual(journal.value, proposed)
            self.assertEqual(read_attempt(journal.events[-1]).attempt_ref, latest.attempt_ref)
            self.assertFalse(any(event.kind == "job_blocked" for event in journal.events))

    async def test_revocation_before_dispatch(self) -> None:
        """登记模型请求后或异步校验参数后失去权限，都必须停止发送。若只是工具被撤下，应返回拒绝回执。"""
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

    async def test_stop_dispatch_before_saving_an_unsent_request(self) -> None:
        """父任务正等最后一次授权。子任务补记未派发期间，授权通过也不能再发出父任务的请求。"""
        clock = LogicalClock()

        async def deny():
            async with execution_window():
                raise RuntimeExecutionInterrupted("lease_lost")

        class Access(Authorization):
            async def check(self, job):
                pending = job.pending_call
                if not job.parent_ref:
                    if pending and pending.attempts and pending.call.call_ref == "parent":
                        ready.set()
                        await saving.wait()
                        authorized.set()
                    return
                registered = job.model_inflight if model else pending and pending.attempts
                if registered:
                    await ready.wait()
                    if delayed:
                        async with execution_window(1, reason="authorization_timeout"):
                            try:
                                await deny()
                            finally:
                                clock.now += 2
                                await asyncio.Future()
                    else:
                        async with asyncio.TaskGroup() as group:
                            group.create_task(deny())

        class Delayed(Journal):
            async def save(self, value, event, *, expected):
                if event.kind == unsent:
                    saving.set()
                    await authorized.wait()
                    # 日志可能在线程里执行。仍须能查询本次保存允许使用的时间。
                    await asyncio.to_thread(remaining_execution_seconds, 1)
                await super().save(value, event, expected=expected)

        for model, delayed in product((False, True), repeat=2):
            unsent = "model_failed" if model else "tool_not_dispatched"
            with self.subTest(unsent=unsent, delayed=delayed), clock.drive():
                ready, saving, authorized = asyncio.Event(), asyncio.Event(), asyncio.Event()
                journal, tools = Delayed(snapshot()), Tools(safe=False)
                runtime = RuntimeEngine(journal.value, model=parallel_reads(journal.value.root_ref),
                                        journal=journal, tools=tools, authorization=Access())
                with self.assertRaises(RuntimeExecutionInterrupted if delayed else ExceptionGroup) as caught:
                    await asyncio.wait_for(runtime.run(), timeout=3)
                failure = caught.exception if delayed else caught.exception.exceptions[0]
                self.assertEqual(str(failure), "lease_lost")
                self.assertEqual(tools.calls, [])
                self.assertEqual(journal.events[-1].kind, unsent)
                self.assertTrue(journal.value.jobs[0].pending_call.unresolved)

    async def test_child_interruption_stops_parent_in_argument_validation(self) -> None:
        """即使校验器捕获取消后仍返回成功，已失去权限的父任务也不能继续执行工具。"""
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
        """父任务的适配器可能把取消转换成传输错误。应用仍应收到子任务保存进度时最初的取消异常。"""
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
        """子任务的提交确认丢失后，根任务必须结束等待，不能依据过时的内存状态再写一条失败记录。"""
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
        """即使快照中的截止时间尚远，工具也受单调时钟的限制。工具自身超时时应保留原异常。"""
        for tool_timeout in (False, True):
            with self.subTest(tool_timeout=tool_timeout):
                await self.check_wait_timeout(tool_timeout)

    async def check_wait_timeout(self, tool_timeout: bool) -> None:
        """每轮等待使用独立的工具错误，以区分适配器自身超时和整轮到期。"""
        failure = TimeoutError("tool_timeout")

        class WaitingTools(Tools):
            async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
                self.calls.append(request.call_ref)
                if tool_timeout:
                    raise failure
                await asyncio.Event().wait()
                raise AssertionError("工具等待应由原轮截止取消")

        tools = WaitingTools(safe=False)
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
        self.assertEqual(runtime.snapshot.jobs[0].reason, None if tool_timeout else "tool_result_unknown")

    async def test_large_batch_can_be_read_from_durable_context_before_answering(self) -> None:
        """模型应能按原索引逐页读回所需事实并完成任务，避免每次恢复都停在同一份过大的快照上。"""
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
        """恢复时跳过已有回执的调用，重试沿用原执行标识并继续计次。尚未执行的调用到首次登记时才取得标识。"""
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
        """保存结束状态前中断，可以再次校验回答。保存后仅丢失确认，重读日志即可。两者都无需重新生成正文。"""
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
        """正文已保存但尚未校验时退出，恢复后应继续校验。即使模型调用次数已用完，也能返回已有的完整回答。"""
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
        """恢复后直接校验同一轮保存的正文和准备回执。再请求一次模型可能丢失已有正文。"""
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
        """准备成功后仍要校验正文。未通过时请模型完整修订，并把再次准备计入原任务的调用次数。"""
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
        """回答被截断后，模型必须保留已有声明并重新生成完整内容。恢复时也不能返回半份回答或只续写末尾。"""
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
        """回复被截断时不能保存残缺的调用计划。恢复时保留已用次数，既不执行其中的工具，也不重发模型请求。"""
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
        """首次写入已经生效，重试却在发送前被拒绝。拒绝回执不能覆盖原请求的未知结果，下一项仍须等待。"""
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
                # 只让重试登记后、执行前的目录查询失败。新引擎初始化时仍能读取原定义。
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
                # 处理器可以返回业务拒绝，但执行前的拒绝无法说明更早的请求是否已经生效。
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
        """即使子任务还没进入执行循环，也要把单独取消它的请求传给根任务，保留已登记的进度供恢复。"""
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
        """子任务正在等待的对象被取消后，父任务无论在查进度还是等结果都应停止，保留后续计划供恢复。"""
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
        # 新引擎可以继续等待子任务，但不能重发该子任务中结果未知的调用。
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
        """子任务写入后丢失回执，父任务不能把它当成普通失败，也不能再委派一次相同的工作。"""
        for mode, parent_deadline in product(("default", "retry", "withdrawn", "limited"), (False, True)):
            with self.subTest(mode=mode, parent_deadline=parent_deadline):
                await self.check_child_recovery(mode, parent_deadline)

    async def check_child_recovery(self, mode: str, parent_deadline: bool) -> None:
        writes: list[str] = []
        observed = []
        clock = LogicalClock()
        budget = ExecutionBudget(clock.now + 30)

        class Writes(Tools):
            async def execute(self, job, request):
                writes.append(job.record_for(request).reference)
                if len(writes) == 1:
                    if parent_deadline:
                        clock.now = budget.deadline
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

        # 三次调用只够委派、等待和首次写入。恢复时不能再为父任务的等待多记一次。
        initial = replace(snapshot(), limits=RuntimeLimits(tool_calls=3)) if mode == "limited" else snapshot()
        journal, model = Journal(initial), Model(respond)
        tools = Writes(safe=mode != "default")
        runtime = engine(journal, model, tools)
        error, reason = ((RuntimeBudgetExhausted, "deadline_exhausted") if parent_deadline
                         else (ConnectionError, "child reply lost"))
        with patch("dawnray_runtime.execution_budget.monotonic", clock), bind_execution_budget(budget):
            with self.assertRaisesRegex(error, reason):
                await runtime.run()
        parent = journal.value.jobs[0]
        self.assertIs(parent.status, JobStatus.RUNNING)
        self.assertEqual(parent.pending_call.call.tool_ref, "agent.wait")
        child = journal.value.jobs[1]
        blocked = parent_deadline and mode == "default"
        self.assertIs(child.status, JobStatus.BLOCKED if blocked else JobStatus.RUNNING)
        self.assertEqual([e.call_ref for e in journal.events if e.kind == "job_blocked"], ["once"] if blocked else [])
        self.assertEqual(child.calls[0].state, "running")
        self.assertEqual(observed, [])
        original = child.calls[0].reference
        self.assertEqual(writes, [original])
        if blocked:
            async def verify(record):
                self.assertEqual(record.reference, original)
                return ToolResult("confirmed")

            await reconcile_call(journal.value, job_ref=child.job_ref, attempt_ref=child.blocked_call.attempt_ref,
                                 verify=verify, journal=journal, authorization=Authorization())

        # 即使沿用原引擎，上轮子任务发出的到期通知也不能阻止重新检查剩余时间。
        if parent_deadline and mode == "retry":
            restored = await runtime.run()
        else:
            restored = await engine(journal, model, Writes(safe=mode != "withdrawn")).run()
        child = restored.jobs[1]
        self.assertEqual((len(restored.jobs), restored.delegations), (2, 1))
        if mode == "retry" or blocked:
            self.assertEqual(writes, [original] if blocked else [original, original])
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
        """必须保留的初始消息已经超限时，无需再请求模型适配器预检，也不能登记新的尝试。"""
        initial = RuntimeConfiguration(limits=RuntimeLimits(input_bytes=1024, delegations=0)).start("r", "x" * 2048)
        journal = Journal(initial)
        model = Model(lambda _: turn(answer="unexpected"))
        with self.assertRaises(ModelInputTooLarge):
            await engine(journal, model, Tools()).run()
        self.assertEqual((journal.events, model.requests, journal.value.model_calls), ([], [], 0))

    async def test_unknown_non_idempotent_call_is_blocked(self) -> None:
        """根任务的调用结果未知且不能重试时，既不能重发原请求，也不能启动等待恢复的子任务。"""
        journal = Journal(snapshot())
        delegate = call("create", "agent.delegate", {"goal": "核对", "role": "reader"})
        model = Model(lambda request: turn(delegate, call("external", "read"))
                      if request.trace_id == journal.value.root_ref else turn(call("child", "read")))
        with self.assertRaises(asyncio.CancelledError):
            await engine(journal, model, Tools(interrupt="external", safe=False)).run()
        # 后来放宽的目录策略不能改变原计划禁止重试的决定。
        resumed = Tools(safe=True)
        result = await engine(journal, model, resumed).run()
        self.assertEqual(resumed.calls, [])
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(result.job("task_test").reason, "tool_result_unknown")
        self.assertIs(result.jobs[1].status, JobStatus.CANCELLED)

    async def test_invalid_model_plan_never_reaches_dispatch(self) -> None:
        """生成结构化回答时不能调用工具。新调用也不能复用历史、临时消息或应用观测中出现过的编号。"""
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
        """原计划只允许读取。即使恢复时开放了写入，原计划中越权的写入请求也不能执行。"""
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
        """即使模型请求了未提供的工具，引擎也只保存原调用和对应反馈，不执行工具。"""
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
        """子任务可用的操作由执行端限制。伪造工具名不能绕过这项限制。"""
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
        """委派已保存后中断，恢复时应找到先前创建的子任务及其父任务，无需再次委派或重置次数。"""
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

    async def test_agent_wait_checks_deadline_before_authorizing_child_result(self) -> None:
        """子任务交回结果时业务到期，父任务不能再向授权服务发起查询。"""
        tree = three_generations()
        initial = replace(tree, jobs=tree.jobs[:2], delegations=1)
        child = initial.jobs[1]
        wall, waiting, late = LogicalClock(), asyncio.Event(), []
        wall.now = initial.deadline_unix - 60

        class Plan(Model):
            async def generate_turn(self, request):
                if request.trace_id == child.job_ref:
                    await waiting.wait()
                    return turn(answer="已核实")
                return turn(call("wait", "agent.wait", {"job_ref": child.job_ref}))

        class Progress(Journal):
            async def save(self, value, event, *, expected):
                await super().save(value, event, expected=expected)
                if event.kind == "tool_started":
                    waiting.set()
                if event.kind == "job_finished" and event.job_ref == child.job_ref:
                    wall.now = initial.deadline_unix

        class Access(Authorization):
            async def check(self, job):
                if wall.now >= initial.deadline_unix:
                    late.append(job.job_ref)

        journal = Progress(initial)
        runtime = RuntimeEngine(initial, model=Plan(lambda _: turn()), journal=journal,
                                tools=Tools(), authorization=Access(), clock=wall)
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await asyncio.wait_for(runtime.run(), timeout=3)
        self.assertIs(journal.value.job(child.job_ref).status, JobStatus.COMPLETED)
        self.assertEqual(late, [])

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
        """read 立即返回 running。取消 wait 不应取消子任务，也不能延长根任务的截止时间。"""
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

        # 第二次等待用尽剩余时间，父任务不能再查询或交付子任务进度。
        with self.assertRaisesRegex(RuntimeBudgetExhausted, "deadline_exhausted"):
            await read_child("wait_two", "agent.wait")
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
        """恢复时若后续任务无法启动，仍要等待已启动的任务退出并关闭未调度的协程。清理过程应保留原异常。"""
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
            """只让第二个协程提交给调度器时失败。第一个协程仍由实际的事件循环调度。"""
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
        """父任务接受最终回答时也要取消仍在运行的子任务，以免迟到的结果改写进度。"""
        journal = Journal(snapshot())
        model = Model(lambda request: turn(call("delegate", "agent.delegate", {"goal": "读取", "role": "reader"}))
                      if request.trace_id == "task_test"
                      and not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                      else turn(answer="完成"))
        result = await engine(journal, model, Tools()).run()
        self.assertIs(result.job(result.root_ref).status, JobStatus.COMPLETED)
        self.assertTrue(all(job.status is not JobStatus.RUNNING for job in result.jobs))

    async def test_parent_exit_waits_for_child_connection_cleanup(self) -> None:
        """父任务先结束，子任务仍需完成连接清理，整轮退出时不能再次取消它。"""
        started, released = asyncio.Event(), asyncio.Event()

        class Service(Tools):
            async def execute(self, job, request):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0.01)
                    released.set()

            async def finalize(self, job, message):
                await started.wait()
                return await super().finalize(job, message)

        def plan(request):
            if request.trace_id != "task_test":
                return turn(call("child", "read"))
            if len(request.messages) == 1:
                return turn(call("delegate", "agent.delegate", {"goal": "读取", "role": "reader"}))
            return turn(answer="完成")

        journal = Journal(snapshot())
        result = await asyncio.wait_for(engine(journal, Model(plan), Service(safe=False)).run(), timeout=3)
        self.assertTrue(released.is_set())
        self.assertIs(result.job(result.root_ref).status, JobStatus.COMPLETED)
        self.assertIsNotNone(result.jobs[1].blocked_call)

    async def test_intermediate_parent_exit_cancels_grandchild_and_rejects_late_result(self) -> None:
        """子任务结束时应关闭它的所有后代。即使外部调用忽略取消并返回，也不能再写入模型结果。"""
        for status in (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.FAILED, JobStatus.BLOCKED):
            with self.subTest(status=status):
                await self.check_parent_exit(status)

    async def check_parent_exit(self, status: JobStatus) -> None:
        grandchild_started, parent_closed, late_result = asyncio.Event(), asyncio.Event(), asyncio.Event()
        tree = three_generations()
        _, child, grandchild = tree.jobs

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

        journal = ObservedJournal(tree)
        runtime = RuntimeEngine(journal.value, model=IndependentModel(lambda request: turn()), journal=journal,
                                tools=ChildTools(safe=False), authorization=Authorization())
        result = await runtime.run()
        self.assertIs(result.job(child.job_ref).status, status)
        self.assertIs(result.job(grandchild.job_ref).status, JobStatus.CANCELLED)
        self.assertIsNone(result.job(grandchild.job_ref).outcome_json)
        self.assertFalse(any(event.job_ref == grandchild.job_ref and event.kind == "model_completed"
                             for event in journal.events))
