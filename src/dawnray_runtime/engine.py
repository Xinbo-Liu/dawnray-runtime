"""调度模型轮次、工具批次和子任务，通过日志原子提交快照与事件。"""

from __future__ import annotations

import asyncio
import json
from asyncio import wait_for
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial
from time import monotonic, time
from uuid import uuid4

from dawnray_runtime.context import project_model_request, read_context_page
from dawnray_runtime.delegation import parse_delegation_arguments
from dawnray_runtime.errors import (
    ModelInputTooLarge,
    ModelNotDispatched,
    ModelRequestChanged,
    ModelResponseInvalid,
    ModelUnavailable,
    RuntimeBudgetExhausted,
    RuntimeExecutionInterrupted,
    RuntimeJobClosed,
)
from dawnray_runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    remaining_execution_seconds,
)
from dawnray_runtime.execution_ports import (
    RuntimeAuthorizationPort,
    RuntimeJournalPort,
    RuntimeToolsPort,
    require_authorized,
)
from dawnray_runtime.model_output import bind_model_content
from dawnray_runtime.native_model import (
    MessageRole,
    ModelMessage,
    StructuredModelRequest,
    ToolCall,
    native_request_fields,
    read_json_object,
)
from dawnray_runtime.ports import ModelPort
from dawnray_runtime.state import (
    CallRecord,
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeSnapshot,
    ToolResult,
)
from dawnray_runtime.tool_catalog import ToolBinding, ToolSpec
from dawnray_runtime.tool_dispatcher import Rejection, ToolDispatcher, plan_calls
from dawnray_runtime.tool_events import ToolEventKind, tool_event
from dawnray_runtime.tool_specs import _CONTEXT, _DELEGATE, _READ, _WAIT
from dawnray_runtime.transitions import (
    CallCounter,
    add_child,
    adopt_turn,
    answer_candidate,
    apply_answer,
    block_unknown,
    record_truncation,
    replace_call,
    unconfirmed_call,
    update_job,
)

_MODEL_NOT_DISPATCHED = "model_not_dispatched"
_RESPONSE_CORRECTION = ModelMessage(role=MessageRole.SYSTEM,
    content_text="上一份回复未形成有效输出。请沿用当前声明、依据和输出格式，完成本次正文或修订要求。")

type _CommitEvent = RuntimeEvent | Callable[[RuntimeSnapshot], RuntimeEvent]


def _json(value: object) -> str:
    """私有日志使用确定 JSON 编码，拒绝非有限数。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _model_failure(reference: str, *, dispatched: bool, reason: str, **details: object) -> RuntimeEvent:
    """每次模型失败都按同一事件格式记录派发事实，容量信息仅在适用时附带。"""
    return RuntimeEvent("model_failed", reference,
                        payload_json=_json({"dispatched": dispatched, "reason": reason, **details}))


def _failure_reason(error: Exception) -> str:
    """模型事件与子任务终态使用同一失败原因。"""
    if isinstance(error, ModelInputTooLarge):
        return "model_input_too_large"
    if isinstance(error, ModelNotDispatched):
        return _MODEL_NOT_DISPATCHED
    if isinstance(error, ModelUnavailable):
        return "model_result_unknown"
    return "execution_failed"


class RuntimeEngine:
    """调度根任务及独立子任务并维护共享快照。应用租约由注入的 journal 所有者核验。"""

    def __init__(
        self,
        snapshot: RuntimeSnapshot,
        *,
        model: ModelPort | None,
        journal: RuntimeJournalPort,
        tools: RuntimeToolsPort,
        authorization: RuntimeAuthorizationPort,
        clock: Callable[[], float] = time,
        log_first_n_model_requests: int | None = None,
    ) -> None:
        """按快照恢复执行模式和共享预算，拒绝重发截断响应中的未决工具批次。

        默认在 model_started 事件中提供完整模型请求。指定非负整数 N 时，整棵任务树仅前 N 次登记含有正文。
        日志实现决定是否保留事件。
        记录偏好不写入快照，接管时如需继续限制记录范围，应再次传入。
        """
        if log_first_n_model_requests is not None and (
                type(log_first_n_model_requests) is not int or log_first_n_model_requests < 0):
            raise ValueError("log_first_n_model_requests_invalid")
        if model is None and not snapshot.host_operation:
            raise ValueError("tool_plan_required")
        if snapshot.host_operation and model is not None:
            raise ValueError("host_operation_cannot_use_model")
        if any(job.status is JobStatus.RUNNING and job.calls and job.incomplete_output for job in snapshot.jobs):
            raise ModelUnavailable("model_result_unknown")
        self.snapshot = snapshot
        self.model, self.journal, self.tools = model, journal, tools
        self.authorization, self.clock = authorization, clock
        self._log_first_n_model_requests = log_first_n_model_requests
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._initial_cancels = 0
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._interrupted: Exception | asyncio.CancelledError | None = None
        self._dispatcher = ToolDispatcher(tools, (
            ToolBinding(_DELEGATE.tool_ref, self._delegate),
            ToolBinding(_READ.tool_ref, self._read_child),
            ToolBinding(_WAIT.tool_ref, self._read_child),
            ToolBinding(_CONTEXT.tool_ref, self._read_context),
        ))

    def _remaining(self) -> float:
        """队列、模型、工具和子任务共用原截止，并传播已触发的根级中断。"""
        if self._interrupted is not None:
            raise self._interrupted
        if self._root_stopping():
            raise asyncio.CancelledError
        remaining = self.snapshot.deadline_unix - self.clock()
        if remaining <= 0:
            raise RuntimeBudgetExhausted("deadline_exhausted")
        try:
            return remaining_execution_seconds(remaining)
        except ExecutionBudgetExhausted:
            raise RuntimeBudgetExhausted("deadline_exhausted") from None

    def _cancelled(self) -> bool:
        """外层运行者收到的取消请求不受模型或工具内部 uncancel 的影响。"""
        return self._owner is not None and self._owner.cancelling() > self._initial_cancels

    def _root_stopping(self) -> bool:
        """根协程已经结束或正在响应取消时，子任务的退出属于本轮清理。"""
        root = self._workers.get(self.snapshot.root_ref)
        return self._cancelled() or (root is not None and (root.done() or root.cancelling() > 0))

    async def _authorize(self, job: RuntimeJob) -> None:
        """只核对授权和任务存活状态。派发边界由调用模型或工具的一方掌握。"""
        self._check_dispatch(job)
        await require_authorized(self.authorization.check(job))
        self._check_dispatch(job)

    def _check_dispatch(self, job: RuntimeJob) -> None:
        """异步准入结束后，按最新任务状态决定是否可发出请求。"""
        self._remaining()
        if self.snapshot.job(job.job_ref).status is not JobStatus.RUNNING:
            raise RuntimeJobClosed("runtime_job_closed")

    async def _receive_content(self, job: RuntimeJob, text: str) -> None:
        """中断后到达的正文分片不再交给宿主。"""
        self._check_dispatch(job)
        await self.tools.receive_content(job, text)

    def _interrupt(self, error: Exception | asyncio.CancelledError) -> None:
        """只保留首次中断，并唤醒可能仍在等待外部响应的根任务。"""
        if self._interrupted is None:
            self._interrupted = error
            root = self._workers.get(self.snapshot.root_ref)
            if root is not None and root is not asyncio.current_task():
                root.cancel()

    async def _change(self, operation: Callable[[RuntimeSnapshot], RuntimeSnapshot], event: _CommitEvent) -> None:
        """将并行任务的变更合入最新根快照。日志提交成功后才更新内存状态并取消已关闭的任务。"""
        async with self._lock:
            self._remaining()
            if self.snapshot.job(self.snapshot.root_ref).status is not JobStatus.RUNNING:
                raise RuntimeJobClosed("runtime_root_closed")
            proposed = operation(self.snapshot)
            if callable(event):
                # 额度检查通过后才按本次提交的序号编码，编码完成时仍须有剩余时间。
                event = event(proposed)
                self._remaining()
            try:
                await self.journal.save(proposed, event, expected=self.snapshot)
            except (RuntimeExecutionInterrupted, asyncio.CancelledError) as error:
                self._interrupt(error)
                raise
            except Exception as error:
                # 存储可能已经提交。确认前不能再从旧快照推导任何新写入。
                failure = RuntimeExecutionInterrupted("journal_commit_unknown")
                self._interrupt(failure)
                raise failure from error
            self.snapshot = proposed
            if self._interrupted is not None:
                raise self._interrupted
        current_worker = asyncio.current_task()
        for reference, worker in tuple(self._workers.items()):
            if (
                self.snapshot.job(reference).status is not JobStatus.RUNNING
                and worker is not current_worker
                and not worker.done()
            ):
                worker.cancel()

    async def _job_change(
        self,
        reference: str,
        operation: Callable[[RuntimeJob], RuntimeJob],
        event: _CommitEvent,
        *,
        counter: CallCounter | None = None,
    ) -> None:
        """根任务预算与当前任务状态一起保存，不允许子任务自己补发预算。"""

        operation_on_tree = partial(update_job, reference=reference, operation=operation, counter=counter)
        await self._change(operation_on_tree, event)

    async def run(self) -> RuntimeSnapshot:
        """单个实例同一时间只接受一次运行。清理完成前不交出执行权。"""
        if self._owner is not None:
            raise RuntimeError("runtime_already_running")
        root = self.snapshot.job(self.snapshot.root_ref)
        if root.status is not JobStatus.RUNNING:
            return self.snapshot
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("runtime_task_required")
        self._owner = owner
        self._initial_cancels = owner.cancelling()
        try:
            remaining = self._remaining()
            budget = ExecutionBudget(monotonic() + remaining)
            timeout = asyncio.timeout(remaining)
            try:
                async with timeout:
                    # 独立根任务可由子任务唤醒，取消不会泄漏到调用方的其他协程。
                    with bind_execution_budget(budget):
                        await self._start_worker(root.job_ref)
                    if self._cancelled():
                        raise asyncio.CancelledError
            except (Exception, asyncio.CancelledError) as error:
                # 适配器可能把取消转换为传输错误，首次中断仍是本轮停止的原因。
                if (isinstance(self._interrupted, Exception)
                        and self._interrupted is not error):
                    raise self._interrupted
                if timeout.expired():
                    raise RuntimeBudgetExhausted("deadline_exhausted") from None
                if isinstance(self._interrupted, asyncio.CancelledError) and self._interrupted is not error:
                    raise self._interrupted
                if self._cancelled() and not isinstance(error, asyncio.CancelledError):
                    raise asyncio.CancelledError from error
                raise
            return self.snapshot
        finally:
            workers = tuple(self._workers.values())
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            try:
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                self._workers.clear()
                self._owner = None

    def _start_worker(self, reference: str) -> asyncio.Task[None]:
        """创建失败时关闭未交付的协程。全部成员由 run 负责回收。"""
        self._check_dispatch(self.snapshot.job(reference))
        operation = self._work(reference)
        try:
            worker = asyncio.create_task(operation, name="agent-" + reference)
        except BaseException:
            operation.close()
            raise
        self._workers[reference] = worker
        if reference != self.snapshot.root_ref:
            worker.add_done_callback(partial(self._child_done, reference))
        return worker

    def _child_done(self, reference: str, worker: asyncio.Future[None]) -> None:
        """协程首次运行前被取消时，只有任务完成回调能收到取消通知。"""
        if (worker.cancelled() and self._interrupted is None
                and self._workers.get(reference) is worker):
            try:
                worker.result()
            except asyncio.CancelledError as error:
                self._child_cancelled(reference, error)

    def _child_cancelled(self, reference: str, error: asyncio.CancelledError) -> None:
        """只有仍在运行的子任务独立取消才中断整轮，父任务已关闭的后代按正常流程回收。"""
        if not self._root_stopping() and self.snapshot.job(reference).status is JobStatus.RUNNING:
            self._interrupt(error)

    async def _block_unknown(self, reference: str, record: CallRecord) -> None:
        """将阻断事件关联到仍需核实的原调用。"""
        await self._job_change(reference, block_unknown, tool_event(ToolEventKind.BLOCKED, reference, record))

    async def _work(self, reference: str) -> None:
        """普通失败局限于当前任务。执行权、存储确认或未决工具发生异常时中断本轮。"""
        try:
            await self._loop(reference)
            return
        except RuntimeJobClosed:
            return
        except asyncio.CancelledError as error:
            # 父任务可能先于完成回调恢复执行。这里同步通知，阻止它继续派发。
            if reference != self.snapshot.root_ref:
                self._child_cancelled(reference, error)
            raise
        except RuntimeExecutionInterrupted as error:
            if self.snapshot.job(self.snapshot.root_ref).status is JobStatus.RUNNING:
                self._interrupt(error)
            raise
        except RuntimeBudgetExhausted as error:
            if (pending := unconfirmed_call(self.snapshot.job(reference))) is not None:
                await self._block_unknown(reference, pending)
                return
            status, reason = JobStatus.BLOCKED, str(error)
        except Exception as error:
            if reference == self.snapshot.root_ref:
                raise
            if unconfirmed_call(self.snapshot.job(reference)) is not None:
                # 未决尝试仍需核实。将原异常交还宿主，避免写入子任务失败终态后失去恢复入口。
                self._interrupt(error)
                raise
            status, reason = JobStatus.FAILED, _failure_reason(error)
        await self._job_change(
            reference, partial(replace, status=status, reason=reason),
            RuntimeEvent("job_" + status.value, reference),
        )

    async def _loop(self, reference: str) -> None:
        """父任务通过恢复检查后才启动直属子任务。新委派由创建方直接调度。"""
        restoring = True
        while True:
            job = self.snapshot.job(reference)
            if job.status is not JobStatus.RUNNING:
                return
            await self._authorize(job)
            if job.model_inflight:
                if job.response_context_json is not None and not job.correcting_response:
                    # 首次生成最终正文时没有工具调用，恢复后可在剩余预算内重新生成。
                    await self._job_change(
                        reference, lambda value: replace(value, model_inflight=False),
                        RuntimeEvent("model_interrupted", reference),
                    )
                    continue
                # 普通轮次或修订请求缺少可采信的结果，保留在途标记并阻断自动重发。
                await self._job_change(
                    reference,
                    lambda value: replace(value, status=JobStatus.BLOCKED, reason="model_result_unknown"),
                    RuntimeEvent("model_interrupted", reference),
                )
                return
            incomplete = job.pending_call
            selected, retry_safe = self._dispatch_options(job, incomplete)
            if incomplete is not None and incomplete.unresolved and not retry_safe:
                await self._block_unknown(reference, incomplete)
                return
            if restoring:
                restoring = False
                for child in self.snapshot.jobs:
                    if child.parent_ref == reference and child.status is JobStatus.RUNNING:
                        self._start_worker(child.job_ref)
            if incomplete is not None:
                await self._call(job, incomplete, selected, retry_safe=retry_safe)
                continue
            if self.model is None:
                # 宿主的成功回执必须已携带终态。拒绝或缺失终态时不能合成成功。
                raise RuntimeExecutionInterrupted("tool_not_completed")
            if job.incomplete_output:
                await self._job_change(reference, record_truncation, RuntimeEvent("model_incomplete", reference))
                continue
            if (candidate := answer_candidate(job)) is not None:
                result = await self.tools.finalize(job, candidate)
                await self._authorize(job)
                event = "answer_feedback" if result.outcome is None else "job_finished"
                await self._job_change(
                    reference, partial(apply_answer, result=result),
                    RuntimeEvent(event, reference, payload_json=result.record_json),
                )
                continue
            await self._model_turn(job, self.model)

    async def _model_turn(self, job: RuntimeJob, model: ModelPort) -> None:
        """预检通过后登记模型尝试。登记后的核权失败仍计次，只有确认未派发才能安全重建请求。"""
        reference = job.job_ref
        selected = self._model_definitions(job)
        context = self.tools.request_context(job, selected)
        if job.correcting_response:
            context = replace(context, messages=(*context.messages, _RESPONSE_CORRECTION))
        tools = tuple(spec.model_definition() for spec in selected)

        projection = project_model_request(job, tools, self.snapshot.limits.input_bytes, context=context)
        while True:
            request = projection.request
            try:
                model.validate_request(request)
                break
            except ModelInputTooLarge as error:
                compacted = projection.compact(job, tools, context, error.capacity)
                if compacted is projection:
                    raise
                projection = compacted

        def started(proposed: RuntimeSnapshot) -> RuntimeEvent:
            limit = self._log_first_n_model_requests
            if limit is not None and proposed.model_calls > limit:
                return RuntimeEvent("model_started", reference)
            return RuntimeEvent("model_started", reference,
                                payload_json=_json(asdict(request, dict_factory=native_request_fields)))

        await self._job_change(
            reference,
            partial(replace, model_inflight=True, calls=(),
                folded_message_indices=projection.folded_message_indices,
                omitted_message_indices=projection.omitted_message_indices),
            started,
            counter="model_calls",
        )
        try:
            # 登记会清空上一轮调用并更新投影。核权与工具选择必须使用同一份已提交任务。
            current = self.snapshot.job(reference)
            await self._authorize(current)
            changed = selected != self._model_definitions(current)
        except Exception:
            # 登记后的核权和工具范围复核都在生成之前。写入仍受原期限、任务状态与租约约束。
            await self._job_change(
                reference, partial(replace, model_inflight=False),
                _model_failure(reference, dispatched=False, reason=_MODEL_NOT_DISPATCHED),
            )
            raise
        try:
            if changed:
                raise ModelRequestChanged("tool_selection_changed")
            self._check_dispatch(job)
            with bind_model_content(partial(self._receive_content, job)):
                turn = await model.generate_turn(request)
            if turn.message.tool_calls and turn.finish_reason != "stop":
                raise ModelUnavailable("model_result_unknown")
            calls = plan_calls(job, request, turn.message.tool_calls, selected)
            if isinstance(request, StructuredModelRequest) and turn.finish_reason == "stop":
                # 完整正文在持久化前须为严格 JSON 对象。具体 Schema 约束由模型适配器核验。
                try:
                    read_json_object(turn.message.content_text)
                except ValueError as error:
                    raise ModelResponseInvalid(ModelResponseInvalid.reason) from error
        except ModelResponseInvalid:
            await self._reject_model_response(job)
            return
        except (ModelInputTooLarge, ModelNotDispatched, ModelUnavailable) as error:
            dispatched = isinstance(error, ModelUnavailable)
            capacity = error.capacity if isinstance(error, ModelInputTooLarge) else None
            recovery = projection.compact(job, tools, context, capacity)
            progressed = recovery is not projection
            await self._job_change(
                reference,
                partial(replace, model_inflight=dispatched,
                    folded_message_indices=recovery.folded_message_indices,
                    omitted_message_indices=recovery.omitted_message_indices),
                _model_failure(reference, dispatched=dispatched, reason=_failure_reason(error),
                               **({"input_capacity": asdict(capacity), "context_compacted": progressed}
                                  if capacity is not None else {})),
            )
            if progressed or isinstance(error, ModelRequestChanged):
                return
            raise
        await self._authorize(self.snapshot.job(reference))
        await self._job_change(
            reference,
            partial(adopt_turn, turn=turn, calls=calls),
            RuntimeEvent("model_completed", reference, payload_json=_json(asdict(turn))),
        )

    async def _reject_model_response(self, job: RuntimeJob) -> None:
        """纠正状态和失败步骤一并持久化。原草稿与修订请求仍按同一消息序列配对。"""
        retry = job.response_context_json is not None and not job.correcting_response
        closed_status = JobStatus.BLOCKED if job.parent_ref is None else JobStatus.FAILED
        await self._job_change(
            job.job_ref,
            partial(replace, model_inflight=False, correcting_response=retry,
                    status=JobStatus.RUNNING if retry else closed_status,
                    reason=None if retry else ModelResponseInvalid.reason),
            _model_failure(job.job_ref, dispatched=True, reason=ModelResponseInvalid.reason),
        )

    def _model_definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """组装和发送模型请求前核对所有候选工具。执行具体调用时只查该工具的当前绑定。"""
        return tuple(spec for spec in self._allowed_tools(job) if self._dispatcher.current_binding(spec) is not None)

    def _allowed_tools(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按任务授权和编排额度选择候选。历史回读工具是否展示由投影器决定。"""
        if job.response_context_json is not None:
            return ()
        selected = self._dispatcher.host_definitions(job)
        if self.model is None:
            return tuple(selected)
        if (
            job.depth < self.snapshot.limits.delegation_depth
            and self.snapshot.delegations < self.snapshot.limits.delegations
        ):
            selected.append(_DELEGATE)
        if any(child.parent_ref == job.job_ref for child in self.snapshot.jobs):
            selected.extend((_READ, _WAIT))
        return (*selected, _CONTEXT)

    def _dispatch_options(self, job: RuntimeJob, record: CallRecord | None) -> tuple[ToolSpec | None, bool]:
        """原计划禁止重发时可直接阻断。只有原计划和当前目录都允许才能安全重试。"""
        if record is None or (record.unresolved and not record.retry_safe):
            return None, False
        selected = self._selected(job, record)
        retry_safe = (record.retry_safe and selected is not None
                      and selected.retry_safe(record.call.arguments_json, operation_id=record.operation_id))
        return selected, retry_safe

    def _selected(self, job: RuntimeJob, record: CallRecord) -> ToolSpec | None:
        """恢复已登记的委派不占用新名额。其他操作需要仍在可用范围内。"""
        tool = record.call.tool_ref
        if (tool == _DELEGATE.tool_ref and record.execution_ref is not None
                and self._delegated_child(job, record.reference) is not None):
            return _DELEGATE
        return next((spec for spec in self._allowed_tools(job) if spec.tool_ref == tool), None)

    def _delegated_child(self, parent: RuntimeJob, execution_ref: str) -> RuntimeJob | None:
        """同一次委派的多次尝试共享一个执行标识和一个子任务。"""
        return next((job for job in self.snapshot.jobs
                     if job.parent_ref == parent.job_ref and job.created_by_call_ref == execution_ref), None)

    async def _reject(self, job: RuntimeJob, record: CallRecord, issue: Rejection, *,
                      started: CallRecord | None = None) -> None:
        """本次拒绝不能替代未决的旧回执。登记前拒绝则一次提交回执和额度。"""
        current = started or record
        if record.unresolved:
            await self._block_unknown(job.job_ref, current)
            return
        result = self._dispatcher.reject(job, record.call, issue)
        if not result.rejected:
            raise ValueError("tool_rejection_required")
        rejected = replace(current, result=result)
        await self._job_change(
            job.job_ref, partial(replace_call, previous=current, updated=rejected),
            tool_event(ToolEventKind.REJECTED, job.job_ref, rejected),
            counter="tool_calls" if started is None else None,
        )

    async def _call(self, job: RuntimeJob, record: CallRecord, selected: ToolSpec | None, *, retry_safe: bool) -> None:
        """先校验当前输入，再登记可执行的尝试。提交期间权限或目录仍可能变化。"""
        reference = job.job_ref
        prepared = await self._dispatcher.prepare(record, selected)
        await self._authorize(job)
        if self._selected(job, record) != selected:
            prepared = None
        if not isinstance(prepared, ToolBinding):
            await self._reject(job, record, prepared)
            return
        call = record.call
        started = replace(record, attempts=record.attempts + 1,
                          execution_ref=record.execution_ref or "call_" + uuid4().hex,
                          retry_safe=retry_safe)
        await self._job_change(
            reference, partial(replace_call, previous=record, updated=started),
            tool_event(ToolEventKind.STARTED, reference, started),
            counter="tool_calls",
        )
        job = self.snapshot.job(reference)
        try:
            await self._authorize(job)
            current = self._selected(job, started)
            binding = self._dispatcher.resolve(started, current) if current == selected else None
        except Exception:
            # 本次尚未进入处理器。更早的不确定尝试不能凭本次失败确认未执行。
            if not record.unresolved:
                unsent = replace(started, absent_through=started.attempts)
                await self._job_change(
                    reference, partial(replace_call, previous=started, updated=unsent),
                    tool_event(ToolEventKind.NOT_DISPATCHED, reference, unsent),
                )
            raise
        if not isinstance(binding, ToolBinding):
            await self._reject(job, record, binding, started=started)
            return
        # 处理器自身抛出的权限错误也可能发生在写入之后，必须保留未决记录。
        self._check_dispatch(job)
        result = await binding.execute(job, call)
        await self._authorize(self.snapshot.job(reference))
        completed = replace(started, result=result)
        await self._job_change(
            reference, partial(replace_call, previous=started, updated=completed),
            tool_event(ToolEventKind.COMPLETED, reference, completed),
        )

    async def _read_context(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """只读取当前任务原上下文。身份由 _call 前后核对，分页不续长截止或发放额度。"""
        arguments = read_json_object(call.arguments_json)
        index, start = arguments.get("message_index"), arguments.get("start", 0)
        maximum = max(1, min(16000, self.snapshot.limits.input_bytes // 32))
        limit = arguments.get("limit", min(2000, maximum))
        if (
            set(arguments) - {"message_index", "start", "limit"}
            or type(index) is not int
            or not 0 <= index < len(job.messages)
            or type(start) is not int
            or start < 0
            or type(limit) is not int
            or not 0 < limit <= maximum
        ):
            return ToolResult("上下文索引或分页参数不符合当前范围。", rejected=True)
        try:
            return ToolResult(read_context_page(job, index, start, limit))
        except ValueError:
            return ToolResult("上下文页起点超出原消息范围。", rejected=True)

    async def _delegate(self, parent: RuntimeJob, call: ToolCall) -> ToolResult:
        """子任务先落库，再独立调度。新任务不能扩大授权范围或自带额度。"""
        execution_ref = parent.record_for(call).reference
        existing = self._delegated_child(parent, execution_ref)
        if existing is not None:
            return ToolResult(_json({"job_ref": existing.job_ref, "status": existing.status.value}))
        try:
            goal, role = parse_delegation_arguments(read_json_object(call.arguments_json))
        except ValueError:
            return ToolResult("委派参数或深度不符合允许范围。", rejected=True)
        reference = "child_" + uuid4().hex
        child = RuntimeJob(
            reference,
            goal,
            self.tools.child_messages(goal, role),
            parent_ref=parent.job_ref,
            created_by_call_ref=execution_ref,
            depth=parent.depth + 1,
            role=role,
        )

        try:
            await self._change(
                partial(add_child, child=child),
                RuntimeEvent(
                    "job_created", reference, call.call_ref, _json({"parent_ref": parent.job_ref, "role": role})
                ),
            )
        except RuntimeBudgetExhausted as error:
            return ToolResult(str(error), rejected=True)
        self._start_worker(reference)
        return ToolResult(_json({"job_ref": reference, "status": child.status.value}))

    async def _read_child(self, parent: RuntimeJob, call: ToolCall) -> ToolResult:
        """读取子任务当前状态或等到子任务结束。等待沿共享截止，不占模型许可。"""
        arguments = read_json_object(call.arguments_json)
        reference = arguments.get("job_ref")
        child = next(
            (job for job in self.snapshot.jobs if job.job_ref == reference and job.parent_ref == parent.job_ref), None
        )
        if set(arguments) != {"job_ref"} or child is None:
            return ToolResult("该子任务引用不属于当前任务。", rejected=True)
        if call.tool_ref == _WAIT.tool_ref and child.status is JobStatus.RUNNING:
            worker = self._workers.get(child.job_ref)
            if worker is not None:
                with suppress(TimeoutError):
                    await wait_for(asyncio.shield(worker), timeout=self._remaining())
            child = self.snapshot.job(child.job_ref)
        worker = self._workers.get(child.job_ref)
        if worker is not None and worker.done() and not worker.cancelled() and worker.exception() is not None:
            await worker
        await require_authorized(self.authorization.check(child))
        record = parent.record_for(call)
        return ToolResult(
            _json(
                {
                    "job_ref": child.job_ref,
                    "call_attempt_ref": record.attempt_ref,
                    "status": child.status.value,
                    "result": None if child.outcome_json is None else read_json_object(child.outcome_json),
                    "reason": child.reason,
                }
            )
        )
