"""应用决定要执行哪项操作，引擎负责记录进度。重启后，应用用相同的业务键找回原操作。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from math import isfinite
from pathlib import Path
from time import time

from dawnray_runtime.configuration import RuntimeConfiguration
from dawnray_runtime.engine import RuntimeEngine
from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import _snapshot_timeout, _timed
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
    """服务可能已经完成操作。在核实结果之前，应暂停所有依赖这次写入的步骤。"""

    reason = TOOL_RESULT_UNKNOWN

    def __init__(self, execution_ref: str) -> None:
        """保留各次尝试共用的执行标识，供应用向外部服务查询原请求。"""
        super().__init__(self.reason)
        self.execution_ref = execution_ref


class _Operation(LocalTools):
    """输入由应用框架校验。执行和核实都使用同一个标识，方便服务识别重试。"""

    def __init__(self, tool: str, operation: ToolOperation, invoke: Callable[[str], Awaitable[str]],
                 authorize: Authorize, validate: Callable[[], None] | None) -> None:
        """把应用选定的操作注册为唯一可用的工具，使首次执行和恢复遵循相同的校验与重试规则。"""
        self.invoke, self.authorize = invoke, authorize
        super().__init__(define_tool(tool_ref=tool, description=tool, parameters={"type": "object"},
                                     operations=(operation,)), validate=validate)

    async def check(self, job: RuntimeJob) -> None:
        """重新检查调用方的权限，并确认操作参数仍与应用最初提供的内容一致。"""
        await self.authorize()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """本次计划只有一项操作。取得回执就可以结束任务，并把两者一起提交。"""
        return ToolResult(await self.invoke(job.record_for(call).reference),
                          outcome=JobStatus.COMPLETED, outcome_json="{}")

    async def run(self, state: RuntimeSnapshot, journal: RuntimeJournalPort,
                  reconcile: Reconcile | None) -> RuntimeSnapshot:
        """每次恢复最多核实一次。确认未生效后若再次失去响应，须重新向服务核实。"""
        root = state.root_ref

        async def dispatch(plan: RuntimeSnapshot) -> RuntimeSnapshot:
            """计划已由应用给出，引擎可以直接执行，无需请求模型。"""
            return await RuntimeEngine(plan, model=None, journal=journal, tools=self, authorization=self).run()

        if state.job(root).status is JobStatus.RUNNING:
            state = await dispatch(state)
        blocked = state.job(root).blocked_call
        if blocked is None:
            return state
        # 还没有可返回的回执。此处超时说明操作已经到期，不能误报为返回回执前的授权超时。
        if time() >= state.deadline_unix:
            raise _snapshot_timeout()
        if reconcile is None:
            return state

        async def verify(record: CallRecord) -> ToolResult | NotApplied | None:
            """用原执行标识查询服务。只有确认的文本才转换为回执，明确未生效和暂时未知要分开处理。"""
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
    """按日志文件、scope 和 key 找回同一项操作。应用负责确保同一时间只有一个执行者。"""

    def __init__(self, path: str | Path, *, configuration: RuntimeConfiguration = RuntimeConfiguration(),
                 delivery_timeout_seconds: float | None = None) -> None:
        """指定保存进度的 SQLite 文件。configuration 只为新操作设置截止时间和调用次数。

        若提供授权回调，读取日志前和返回回执前会分别检查权限。delivery_timeout_seconds 限制
        每次检查可以等待多久，必须是有限正数，默认使用 configuration.timeout_seconds。
        修改这项设置不会延长原操作的执行期限。
        """
        if str(path) in {"", ":memory:"}:
            raise ValueError("journal_file_required")
        limit = configuration.timeout_seconds if delivery_timeout_seconds is None else delivery_timeout_seconds
        if type(limit) not in (float, int) or not isfinite(limit) or limit <= 0:
            raise ValueError("delivery_timeout_invalid")
        self.delivery_timeout_seconds = limit
        self.path = Path(path).absolute()
        self.configuration = configuration

    async def execute(
        self, *, scope: str, key: str, tool: str, arguments: dict[str, object],
        invoke: Callable[[str], Awaitable[str]], recovery: ToolRecovery = "block_unknown",
        reconcile: Reconcile | None = None, authorize: Authorize | None = None,
        validate: Callable[[], None] | None = None,
    ) -> str:
        """执行或恢复一项操作，返回已确认的文本回执。

        scope 区分应用、租户和资源，key 标识其中一次操作。重启后请沿用原值。工具名和按统一格式
        编码的 JSON 参数也必须匹配。若需要分别执行两次，即使参数相同也要分配两个键。

        读取日志、处理操作和返回回执时都可能调用 authorize。只有返回 None 才表示允许。
        validate 只在准备执行工具时同步校验输入。invoke 收到的执行标识在重试时保持不变。
        读取已有回执会跳过输入校验和工具执行。即使操作已到期，仍可在权限检查通过后读取。

        授权中的查询超时后，若日志确认本次未派发，且没有更早的写入待核实，可在原期限和剩余次数内
        用原键继续。同一次回调接连遇到多项运行时超时且未能按时返回时，报告最早发生的超时。

        要停止本次操作，请取消等待 execute 的任务。authorize、invoke 和 reconcile 收到
        asyncio.CancelledError 后，应在有限时间内清理资源，再重新抛出原异常。执行器已向授权回调
        转发取消时，授权到期不会再次打断清理。仅取消回调内部的等待后正常返回，执行器可能将其视为成功。
        取消不会撤回请求或中断已确定的到期收尾。

        validate 或 invoke 抛出普通异常时，若本轮仍有时间，调用方会收到原异常。若已经到期，
        引擎会执行到期收尾。校验失败时不会登记新尝试，处理器报错时服务可能已收到请求。

        上层时限先到时，原操作可能仍有时间。恢复时默认暂停结果未知的调用。只有原计划和
        当前策略都允许 safe_retry，且权限、时间和剩余次数均满足要求，才会自动重试。

        操作阻塞后，每次 execute 最多调用一次 reconcile。该回调按执行标识只读查询服务，
        查到原回执则返回文本，仍无法确定则返回 None。只有此前所有尝试均未生效且今后也不可能
        生效，才能返回 NotApplied() 允许再试一次。

        原期限内结果仍未知时抛出 ToolOutcomeUnknown。操作到期仍无结果时报告 deadline_exhausted，
        可用 inspect_expired 核实。若引擎等待日志确认回执时到期，通常也报告 deadline_exhausted。
        已取得回执、在最后一次权限检查期间到期时报告 delivery_timeout。已确认的回执可在下次授权后读取。
        """
        target = OperationTarget(scope=scope, key=key, tool=tool, arguments=arguments)
        root, call = target.bind()
        operation = ToolOperation("execute", recovery=recovery)

        async def check_intent() -> None:
            """应用回调可以改动传入的对象。按原 JSON 复查，避免把另一项操作的结果记到原键下。"""
            if authorize is not None:
                await require_authorized(authorize())
            target.check_arguments(call)

        # 先检查权限再查日志，防止未获授权的调用方从冲突或读取错误推断某项操作是否存在。
        if authorize is not None:
            await _timed(check_intent, self.delivery_timeout_seconds, "authorization_timeout")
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

        # 记住进入本次调用时的状态。只有此前已保存的回执可以在到期后读取。
        # 若在本次执行结束后才判断，就会错误地放宽新结果的返回期限。
        cached = job.status is JobStatus.COMPLETED
        if not cached:
            tools = _Operation(tool, operation, invoke, check_intent, validate)
            state = await tools.run(state, journal, reconcile)
            job = state.job(root)
        # 只有已有回执可在操作到期后读取。结果仍未知时，区分操作到期和授权检查自身超时。
        pending = job.blocked_call
        limit = self.delivery_timeout_seconds
        reason = "delivery_timeout"
        expiry_reason = "deadline_exhausted" if pending is not None else reason
        if not cached:
            remaining = state.deadline_unix - time()
            if remaining <= limit:
                limit, reason = remaining, expiry_reason
        await _timed(check_intent, limit, reason)
        # 等待受单调时钟约束。授权期间系统时间也可能向前调整，返回新结果前须复查原期限。
        if not cached and time() >= state.deadline_unix:
            raise _snapshot_timeout(expiry_reason)
        if pending is not None:
            raise ToolOutcomeUnknown(pending.reference)
        record, = job.calls
        if job.status is not JobStatus.COMPLETED or record.result is None or record.result.rejected:
            raise RuntimeExecutionInterrupted(job.reason or "tool_not_completed")
        return record.result.content_text
