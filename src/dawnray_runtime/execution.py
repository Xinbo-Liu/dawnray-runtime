"""宿主负责规划，原生引擎执行单项工具。按宿主提供的业务身份恢复同一次操作。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from math import isfinite
from pathlib import Path
from time import time

from dawnray_runtime.configuration import RuntimeConfiguration
from dawnray_runtime.engine import RuntimeEngine
from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window
from dawnray_runtime.execution_ports import RuntimeJournalPort, require_authorized
from dawnray_runtime.identity import OperationTarget, operation_job
from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import MessageRole, ModelMessage, ToolCall
from dawnray_runtime.reconciliation import NotApplied, reconcile_call
from dawnray_runtime.sqlite import SQLiteJournal
from dawnray_runtime.state import TOOL_RESULT_UNKNOWN, CallRecord, JobStatus, RuntimeJob, RuntimeSnapshot, ToolResult
from dawnray_runtime.tool_catalog import ToolOperation, ToolRecovery, define_tool

type Authorize = Callable[[], Awaitable[None]]
type Reconcile = Callable[[str], Awaitable[str | NotApplied | None]]


class ToolOutcomeUnknown(RuntimeExecutionInterrupted):
    """外部系统可能已执行这次操作，未核实前不得继续依赖它的动作。"""

    reason = TOOL_RESULT_UNKNOWN

    def __init__(self, execution_ref: str) -> None:
        super().__init__(self.reason)
        self.execution_ref = execution_ref


class _Operation(LocalTools):
    """参数由宿主框架校验。重试与核实时沿用同一个外部执行标识。"""

    def __init__(self, tool: str, operation: ToolOperation, invoke: Callable[[str], Awaitable[str]],
                 authorize: Authorize, validate: Callable[[], None] | None) -> None:
        self.invoke, self.authorize = invoke, authorize
        super().__init__(define_tool(tool_ref=tool, description=tool, parameters={"type": "object"},
                                     operations=(operation,)), validate=validate)

    async def check(self, job: RuntimeJob) -> None:
        """按宿主绑定的业务身份重新核对权限和原始参数。"""
        await self.authorize()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """这项操作就是全部计划，回执可与终态在同一事务提交。"""
        return ToolResult(await self.invoke(job.record_for(call).reference),
                          outcome=JobStatus.COMPLETED, outcome_json="{}")

    async def run(self, state: RuntimeSnapshot, journal: RuntimeJournalPort,
                  reconcile: Reconcile | None) -> RuntimeSnapshot:
        """只核实一次阻塞的原尝试。确认未生效后重试若再次失联，必须等待新证据。"""
        root = state.root_ref

        async def dispatch(plan: RuntimeSnapshot) -> RuntimeSnapshot:
            """复用原生引擎执行宿主计划，不向模型发出请求。"""
            return await RuntimeEngine(plan, model=None, journal=journal, tools=self, authorization=self).run()

        if state.job(root).status is JobStatus.RUNNING:
            state = await dispatch(state)
        blocked = state.job(root).blocked_call
        if blocked is None or reconcile is None:
            return state

        async def verify(record: CallRecord) -> ToolResult | NotApplied | None:
            """用稳定执行标识回查，将确认的文本包装成回执，区分未生效和证据不足。"""
            evidence = await reconcile(record.reference)
            if evidence is None or type(evidence) is NotApplied:
                return evidence
            if not isinstance(evidence, str):
                raise ValueError("invalid_reconciliation_evidence")
            return ToolResult(evidence)

        state = await reconcile_call(state, job_ref=root, attempt_ref=blocked.attempt_ref,
                                     verify=verify, journal=journal, authorization=self)
        if state.job(root).status is JobStatus.RUNNING:
            return await dispatch(state)
        return state


class ToolExecutor:
    """按日志文件、scope 和 key 定位一次操作。宿主负责确保同一身份只有一个活动执行者。"""

    def __init__(self, path: str | Path, *, configuration: RuntimeConfiguration = RuntimeConfiguration(),
                 delivery_timeout_seconds: float | None = None) -> None:
        """固定 SQLite 日志路径。读前和交付前各自限时，默认采用 configuration 的操作时限。"""
        if str(path) in {"", ":memory:"}:
            raise ValueError("journal_file_required")
        limit = configuration.timeout_seconds if delivery_timeout_seconds is None else delivery_timeout_seconds
        if type(limit) not in (float, int) or not isfinite(limit) or limit <= 0:
            raise ValueError("delivery_timeout_invalid")
        self.delivery_timeout_seconds = limit
        self.path = Path(path).absolute()
        self.configuration = configuration

    async def _check_delivery(self, authorize: Authorize, state: RuntimeSnapshot, *, cached: bool) -> None:
        """当次交付沿用操作期限。已保存结果可单独限时核权，绝不重开原操作。"""
        limit = self.delivery_timeout_seconds
        if not cached:
            limit = min(limit, state.deadline_unix - time())
        async with execution_window(limit, reason="delivery_timeout"):
            await authorize()

    async def execute(
        self, *, scope: str, key: str, tool: str, arguments: dict[str, object],
        invoke: Callable[[str], Awaitable[str]], recovery: ToolRecovery = "block_unknown",
        reconcile: Reconcile | None = None, authorize: Authorize | None = None,
        validate: Callable[[], None] | None = None,
    ) -> str:
        """执行或恢复同一工具和 JSON 参数绑定的操作，返回已确认的文本回执。

        提供 authorize 时，读日志前、处理操作和交付结果时都会核权。
        validate 只在准备派发时校验输入，读取或核实回执时跳过。
        invoke 接收稳定的执行标识。首次调用异常向外传播，恢复时按原计划和当前策略决定能否安全重试。
        写入仍有疑问时可用 reconcile 回查。无法确认且不能重试时抛出 ToolOutcomeUnknown。
        """
        target = OperationTarget(scope=scope, key=key, tool=tool, arguments=arguments)
        root, call = target.bind()
        operation = ToolOperation("execute", recovery=recovery)

        async def check_intent() -> None:
            """宿主回调能接触可变实参。按原 JSON 复核，避免把改写后的操作记到原身份下。"""
            if authorize is not None:
                await require_authorized(authorize())
            target.check_arguments(call)

        # 先核权再读取，避免未获授权的请求通过冲突或读取错误推断操作是否存在。
        if authorize is not None:
            async with execution_window(self.delivery_timeout_seconds, reason="authorization_timeout"):
                await check_intent()
        journal = SQLiteJournal(self.path)
        state = await journal.load(root)
        if state is None:
            state = self.configuration.start(root, tool)
            job = state.job(root)
            message = ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))
            record = CallRecord(call, operation.operation_id, operation.retry_safe)
            state = replace(state, host_operation=True,
                            jobs=(replace(job, messages=(*job.messages, message), calls=(record,)),))
        job = operation_job(state, call)

        # 已完成操作只核对意图和交付权限，无需重建工具目录或执行引擎。
        cached = job.status is JobStatus.COMPLETED
        if not cached:
            tools = _Operation(tool, operation, invoke, check_intent, validate)
            state = await tools.run(state, journal, reconcile)
            job = state.job(root)
        await self._check_delivery(check_intent, state, cached=cached)
        if (pending := job.blocked_call) is not None:
            raise ToolOutcomeUnknown(pending.reference)
        record, = job.calls
        if job.status is not JobStatus.COMPLETED or record.result is None or record.result.rejected:
            raise RuntimeExecutionInterrupted(job.reason or "tool_not_completed")
        return record.result.content_text
