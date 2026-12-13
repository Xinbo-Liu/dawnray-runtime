"""宿主负责规划，原生引擎执行单项工具。按宿主提供的业务身份恢复同一次操作。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from hashlib import sha256
from math import isfinite
from pathlib import Path
from time import time

from dawnray_runtime.configuration import RuntimeConfiguration
from dawnray_runtime.engine import RuntimeEngine
from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window
from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import MessageRole, ModelMessage, ToolCall
from dawnray_runtime.reconciliation import NotApplied, reconcile_call
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import CallRecord, JobStatus, RuntimeJob, RuntimeSnapshot, ToolResult
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json
from dawnray_runtime.tool_catalog import ToolOperation, ToolRecovery, define_tool

type Authorize = Callable[[], Awaitable[None]]
type Reconcile = Callable[[str], Awaitable[str | NotApplied | None]]


class ToolOutcomeUnknown(RuntimeExecutionInterrupted):
    """外部系统可能已执行这次操作，未核实前不得继续依赖它的动作。"""

    def __init__(self, execution_ref: str) -> None:
        super().__init__("tool_result_unknown")
        self.execution_ref = execution_ref


class _Operation(LocalTools):
    """参数由宿主框架校验。重试与核实时沿用同一个外部执行标识。"""

    def __init__(self, tool: str, operation: ToolOperation, invoke: Callable[[str], Awaitable[str]],
                 authorize: Authorize | None, validate: Callable[[], None] | None) -> None:
        self.invoke, self.authorize = invoke, authorize
        super().__init__(define_tool(tool_ref=tool, description=tool, parameters={"type": "object"},
                                     operations=(operation,)), validate=validate)

    async def check(self, job: RuntimeJob) -> None:
        if self.authorize is not None:
            await self.authorize()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """这项操作就是全部计划，回执可与终态在同一事务提交。"""
        return ToolResult(await self.invoke(job.record_for(call).reference),
                          outcome=JobStatus.COMPLETED, outcome_json="{}")


class ToolExecutor:
    """同一文件内用 scope 隔离租户和工作流，用 key 标识业务操作。每个键只允许一个活动执行者。"""

    def __init__(self, path: str | Path, *, configuration: RuntimeConfiguration = RuntimeConfiguration(),
                 delivery_timeout_seconds: float | None = None) -> None:
        if str(path) in {"", ":memory:"}:
            raise ValueError("journal_file_required")
        limit = configuration.timeout_seconds if delivery_timeout_seconds is None else delivery_timeout_seconds
        if type(limit) not in (float, int) or not isfinite(limit) or limit <= 0:
            raise ValueError("delivery_timeout_invalid")
        self.delivery_timeout_seconds = limit
        self.path = Path(path).absolute()
        self.configuration = configuration

    async def _check_delivery(self, tools: _Operation, state: RuntimeSnapshot, *, cached: bool) -> None:
        """当次交付沿用操作期限。已保存结果可单独限时核权，绝不重开原操作。"""
        limit = self.delivery_timeout_seconds
        if not cached:
            limit = min(limit, state.deadline_unix - time())
        async with execution_window(limit, reason="delivery_timeout"):
            await tools.check(state.jobs[0])

    async def execute(
        self, *, scope: str, key: str, tool: str, arguments: dict[str, object],
        invoke: Callable[[str], Awaitable[str]], recovery: ToolRecovery = "block_unknown",
        reconcile: Reconcile | None = None, authorize: Authorize | None = None,
        validate: Callable[[], None] | None = None,
    ) -> str:
        """同一业务键固定工具和 JSON 参数。每次准备派发都调用 validate，读取或核实回执时跳过。"""
        if not isinstance(scope, str) or not scope.strip() or not isinstance(key, str) or not key.strip():
            raise ValueError("operation_identity_required")
        encoded = dumps_canonical_json(arguments)
        if type(arguments) is not dict or loads_strict_json(encoded) != arguments:
            raise ValueError("json_object_required")
        root = "operation_" + sha256(dumps_canonical_json([scope, key]).encode()).hexdigest()
        operation = ToolOperation("execute", recovery=recovery)
        call = ToolCall(call_ref=key, tool_ref=tool, arguments_json=encoded)
        tools = _Operation(tool, operation, invoke, authorize, validate)
        journal = SQLiteJournal(self.path)
        state = await journal.load(root)
        if state is None:
            state = self.configuration.start(root, tool)
            job = state.jobs[0]
            message = ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))
            record = CallRecord(call, operation.operation_id, recovery == "safe_retry")
            state = replace(state, host_operation=True,
                            jobs=(replace(job, messages=(*job.messages, message), calls=(record,)),))
        job = state.job(root)
        if not state.host_operation or job.calls[0].call != call:
            raise ValueError("operation_identity_conflict")

        async def verify(record: CallRecord) -> ToolResult | NotApplied | None:
            evidence = await reconcile(record.reference) if reconcile is not None else None
            if evidence is None or type(evidence) is NotApplied:
                return evidence
            if not isinstance(evidence, str):
                raise ValueError("invalid_reconciliation_evidence")
            return ToolResult(evidence)

        async def run(plan: RuntimeSnapshot) -> RuntimeSnapshot:
            """只执行宿主已经确定的计划，不向模型发出额外请求。"""
            return await RuntimeEngine(plan, model=None, journal=journal, tools=tools, authorization=tools).run()

        # 已保存的阻断只允许核实一次。证据不能跨越再次派发后的新尝试。
        cached = job.status is JobStatus.COMPLETED
        if job.status is JobStatus.RUNNING:
            state = await run(state)
        if state.jobs[0].reason == "tool_result_unknown" and reconcile is not None:
            state = await reconcile_call(
                state, job_ref=root, attempt_ref=state.jobs[0].calls[0].attempt_ref,
                verify=verify, journal=journal, authorization=tools,
            )
            if state.jobs[0].status is JobStatus.RUNNING:
                state = await run(state)
        job = state.jobs[0]
        record = job.calls[0]
        await self._check_delivery(tools, state, cached=cached)
        if job.reason == "tool_result_unknown":
            raise ToolOutcomeUnknown(record.reference)
        if job.status is not JobStatus.COMPLETED or record.result is None or record.result.rejected:
            raise RuntimeExecutionInterrupted(job.reason or "tool_not_completed")
        return record.result.content_text
