"""让模型、工具和子任务从同一份已提交的快照继续执行。

每个工作任务只提出自己的变更。引擎把变更合入最新的任务树，将快照和事件一起提交。
只有日志确认保存成功，下一步才能依赖这次变更。这样，重启后读到的进度与运行时采用的进度一致。
"""

from __future__ import annotations

import asyncio
import json
from asyncio import wait_for
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from functools import partial
from time import time
from uuid import uuid4

from dawnray_runtime._execution_control import Stop, interruptions, journal_commit, unknown_commit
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
    _TimedScope,
    _Window,
    _finalization_budget,
    _only_timeouts,
    _remaining_operation,
    _snapshot_timeout,
    _wait_for_cleanup,
    _worker_callback,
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
    closing_jobs,
    record_truncation,
    replace_call,
    unconfirmed_call,
    update_job,
)

_FINALIZATION_SECONDS = 1.0
_MODEL_NOT_DISPATCHED = "model_not_dispatched"
_RESPONSE_CORRECTION = ModelMessage(role=MessageRole.SYSTEM,
    content_text="上一份回复未形成有效输出。请沿用当前声明、依据和输出格式，完成本次正文或修订要求。")

type _CommitEvent = RuntimeEvent | Callable[[RuntimeSnapshot], RuntimeEvent]


def _json(value: object) -> str:
    """将内部事件编码为紧凑的 JSON，拒绝无穷大和 NaN。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _model_failure(reference: str, *, dispatched: bool, reason: str, **details: object) -> RuntimeEvent:
    """记录失败前请求是否已经发出。只有超出容量限制时才附上容量信息。"""
    return RuntimeEvent("model_failed", reference,
                        payload_json=_json({"dispatched": dispatched, "reason": reason, **details}))


def _failure_status(error: BaseException, *, root: bool, pending: CallRecord | None) -> JobStatus | None:
    """返回当前任务可以自行保存的终态。返回 None 表示异常要传给入口，须先停止整轮派发。"""
    if not isinstance(error, Exception) or next(interruptions(error), None) is not None:
        return None
    if _only_timeouts(error):
        # 局部超时不代表原操作已经到期。只有可能已生效的写入才需要阻塞核实。
        return JobStatus.BLOCKED if pending is not None else None
    if isinstance(error, RuntimeBudgetExhausted):
        return JobStatus.BLOCKED
    return None if root or pending is not None else JobStatus.FAILED


def _failure_reason(error: BaseException) -> str:
    """将同一异常映射到一致的原因码，让模型失败事件和子任务的停止原因可以相互核对。"""
    if isinstance(error, ModelInputTooLarge):
        return "model_input_too_large"
    if isinstance(error, ModelNotDispatched):
        return _MODEL_NOT_DISPATCHED
    if isinstance(error, ModelUnavailable):
        return "model_result_unknown"
    return "execution_failed"


class _Run(_TimedScope):
    """一次 run 的生命周期。只观察入口收到的取消，工作任务可能自行处理局部超时。"""

    def __init__(self, engine: RuntimeEngine, owner: asyncio.Task) -> None:
        super().__init__(owner=owner)
        self.engine: RuntimeEngine | None = engine
        self.initial_cancels = owner.cancelling()
        self.budget = ExecutionBudget.after(engine.snapshot.deadline_unix - engine.clock())
        self.wakeup: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.interruption: BaseException | None = None
        # 多个回调同时到期时，按首次报告中断的顺序检查，只有一个分支可以补记未派发。
        self.pending: dict[_Window, None] = {}
        self.cancellation: asyncio.CancelledError | None = None
        self.stopping_job: str | None = None
        self.retiring: set[str] = set()
        self.finalization: ExecutionBudget | None = None

    def close(self) -> None:
        """独立任务仍能读到停止原因，但不应因此保留整棵任务树和原调用者。"""
        self.stopped = self.stopped or "cancelled"
        super().close()
        self.pending.clear()
        self.retiring.clear()
        self.engine = self.parent = self.interruption = self.cancellation = self.stopping_job = None

    def watch(self, window: _Window, *, done: bool = False) -> None:
        """共用期限时本轮会直接停止。只有可能先到期的回调才需要另行观察。"""
        super().watch(window, done=done)
        if window.limit is self.limit:
            return
        if not done:
            self.pending[window] = None
        elif window in self.pending:
            del self.pending[window]
            self.check_window(window)

    def branch(self, window: _Window) -> str | None:
        """沿原调用链定位本轮分支。中间任一分支已关闭时，迟到的提交由该分支单独核实。"""
        origin = window.parent
        while origin:
            parent, job = origin
            if isinstance(parent, _Run) and parent.closed(job):
                break
            if parent is self:
                return job
            origin = parent.parent
        return None

    def check_window(self, window: _Window) -> None:
        """其他分支可能先于定时通知恢复。派发前和回调退出时都按最新进度判断。"""
        if window.overdue() and (job := self.branch(window)) is not None:
            if window.failure is not None:
                self.record(window.failure)
            if window.unconfirmed is not None:
                self.record(unknown_commit(window.unconfirmed))
            self.stop_dispatch(job)

    def stop_dispatch(self, reference: str) -> None:
        """只有首先发现中断的分支可以在原期限内补记未派发。"""
        if self.stopping_job is None:
            self.stopping_job = reference
            self.journal_only = True

    def closed(self, job: str | None) -> bool:
        engine = self.engine
        return job is not None and engine is not None and engine.snapshot.job(job).status is not JobStatus.RUNNING

    def interrupt(self, error: BaseException) -> None:
        """保留唤醒 run 的原始异常，包括应用尚未处理的异常组。"""
        if self.interruption is None:
            self.interruption = error
            self.wakeup.set_result(None)

    def child_stopped(self, reference: str, error: BaseException) -> None:
        """普通失败已在分支内处理。传出子任务的异常中，只有分支关闭或整轮停止引起的取消无需再次通知。"""
        if not isinstance(error, asyncio.CancelledError) or self.stop(reference) is None:
            self.interrupt(error)

    def child_done(self, reference: str, worker: asyncio.Future[None]) -> None:
        """等待补记的入口需要知道分支已退出。协程启动前的取消也只能在这里观察。"""
        if self.stopped or self.interruption is not None:
            return
        if self.stopping_job == reference and self.failure is not None:
            self.interrupt(self.failure)
        elif worker.cancelled():
            try:
                worker.result()
            except asyncio.CancelledError as error:
                self.child_stopped(reference, error)

    def cancel_workers(self) -> None:
        """分支关闭与整轮退出共用一次通知。任务组也会发出取消，不能用其计数推断引擎是否已通知。"""
        assert self.engine is not None
        current = asyncio.current_task()
        for reference, worker in self.engine._workers.items():
            if worker is current or worker.done() or reference in self.retiring:
                continue
            if self.stopped or self.closed(reference):
                self.retiring.add(reference)
                worker.cancel()

    def cancelling(self) -> bool:
        """只看进入 run 以后发给调用者的取消请求。"""
        return self.owner is not None and self.owner.cancelling() > self.initial_cancels

    async def drain(self, tasks: tuple[asyncio.Task[None], ...]) -> None:
        """等待已停止的工作任务或收尾提交。入口收到取消时保留首次异常，不再打断清理。"""
        cancellation = await _wait_for_cleanup(tasks, self.limit, self.cancellation)
        if cancellation is not None and self.limit.signalled(cancellation):
            # 到期通知先送达时，asyncio 可能没有递送后一次取消的消息。
            assert self.owner is not None
            cancellation = asyncio.CancelledError() if self.owner.uncancel() > self.initial_cancels else None
        self.cancellation = cancellation

    def overdue(self, budget: ExecutionBudget | None = None) -> bool:
        """派发看本轮最早的期限。收尾判断能否安全重试时，只查原操作的剩余时间。"""
        engine = self.engine
        return super().overdue(budget) or (engine is not None and engine.clock() >= engine.snapshot.deadline_unix)

    def stop(self, job: str | None = None) -> Stop | None:
        """已提交的分支状态决定该分支是否关闭。整轮稍后停止不会改变它的归属。"""
        engine = self.engine
        if self.closed(job):
            return "closed"
        if reason := super().stop():
            return reason
        if engine is None or self.cancelling():
            return "cancelled"
        if self.overdue():
            return "expired"
        if self.interruption is not None:
            return "cancelled"
        # 日志线程也可检查剩余时间。遍历期间，事件循环可能已收到其他回调的中断。
        for window in tuple(self.pending):
            self.check_window(window)
        if self.journal_only:
            # 补记时已撤销所有任务的执行资格。只有日志传输可以继续使用原期限。
            return "cancelled" if job is not None else None
        # 根任务可能已经退出，run 还没来得及回收刚调度的子任务。
        root = engine._workers.get(engine.snapshot.root_ref)
        if root is not None and root.done():
            return "cancelled"
        return None


class RuntimeEngine:
    """协调一棵任务树内的并发执行。应用若用租约控制写入权，需在日志提交时核验租约。"""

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
        """用快照中已有的进度和剩余次数启动引擎。

        仅当快照标明这是一项由应用规划的单项操作时，才可以传入 model=None。其他任务必须提供模型。
        clock 返回 Unix 秒数，用于比较快照中的截止时间。等待期间还受单调时钟和上层时限约束。

        log_first_n_model_requests 默认保留每次登记的完整请求。传入 0 只登记事件，传入正整数 N
        则只保留整棵任务树前 N 次登记的请求正文。恢复时，计数沿用快照中的 model_calls，
        上限需要重新传入。是否持久保存事件取决于日志实现。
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
        self._run: _Run | None = None
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._journal_error: str | None = None
        self._dispatcher = ToolDispatcher(tools, (
            ToolBinding(_DELEGATE.tool_ref, self._delegate),
            ToolBinding(_READ.tool_ref, self._read_child),
            ToolBinding(_WAIT.tool_ref, self._read_child),
            ToolBinding(_CONTEXT.tool_ref, self._read_context),
        ))

    def _remaining(self) -> float:
        """派发或提交前先检查本轮是否仍可继续，再计算可用时间。"""
        if self._run is not None and self._run.interruption is not None:
            raise self._run.interruption
        try:
            return _remaining_operation(self.snapshot.deadline_unix - self.clock())
        except ExecutionBudgetExhausted:
            if self._run is None:
                raise _snapshot_timeout() from None
            raise self._run.timeout() from None

    async def _authorize(self, job: RuntimeJob) -> None:
        """授权期间任务也可能被关闭。检查权限前后都要核对任务状态，工具是否仍可用由调用方另行确认。"""
        self._check_dispatch(job)
        with _worker_callback():
            await require_authorized(self.authorization.check(job))
        self._check_dispatch(job)

    def _check_dispatch(self, job: RuntimeJob) -> None:
        """等待授权或校验期间，父任务可能已经关闭了当前任务。发送前按最新快照再确认一次。"""
        self._remaining()
        if self.snapshot.job(job.job_ref).status is not JobStatus.RUNNING:
            raise RuntimeJobClosed("runtime_job_closed")

    async def _receive_content(self, job: RuntimeJob, text: str) -> None:
        """只把执行期间收到的正文片段转交给应用，中断后丢弃迟到的内容。"""
        self._check_dispatch(job)
        with _worker_callback():
            await self.tools.receive_content(job, text)

    @contextmanager
    def _handle_failure(self, reference: str, error: BaseException, *,
                        pending: CallRecord | None = None) -> Iterator[JobStatus | None]:
        """补记未派发和结束任务时采用相同的停止规则。补记失败时仍要保留影响恢复的原中断。"""
        run = self._run
        assert run is not None
        try:
            if run.stopping_job != reference:
                self._remaining()
                status = _failure_status(error, root=reference == self.snapshot.root_ref, pending=pending)
                if status is not None:
                    yield status
                    return
                run.stop_dispatch(reference)
            # 补记结束后，原异常从工作任务传出，无需再次判断停止原因。
            with run.bind():
                yield None
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as stop:
            if stop is not error and not run.closed(reference):
                run.record(error)
            raise

    async def _change(self, operation: Callable[[RuntimeSnapshot], RuntimeSnapshot], event: _CommitEvent) -> None:
        """在锁内把当前变更应用到最新快照，等日志确认后再停止已关闭的任务。"""
        async with self._lock:
            self._remaining()
            if self.snapshot.job(self.snapshot.root_ref).status is not JobStatus.RUNNING:
                raise RuntimeJobClosed("runtime_root_closed")
            proposed = operation(self.snapshot)
            if callable(event):
                # 先检查可用次数，再按本次更新后的计数决定是否编码请求正文。编码也可能耗尽剩余时间。
                event = event(proposed)
                self._remaining()
            await self._commit(proposed, event)
            if self._run is not None and self._run.interruption is not None:
                raise self._run.interruption
        if self._run is not None:
            self._run.cancel_workers()

    async def _commit(self, proposed: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """调用方持锁并完成检查后，在此等待日志确认。确认前仍以原快照为准。"""
        run = self._run
        try:
            with journal_commit(run.parent[0] if run and run.parent else None):
                await self.journal.save(proposed, event, expected=self.snapshot)
        except (RuntimeExecutionInterrupted, asyncio.CancelledError) as error:
            # 只有本日志的保存失败才会使当前版本失效。内层操作有独立的写入权。
            self._journal_error = (str(error) if isinstance(error, RuntimeExecutionInterrupted)
                                   else "journal_commit_unknown")
            if run is not None:
                run.record(error)
                run.interrupt(error)
            raise
        self.snapshot = proposed

    async def _job_change(
        self,
        reference: str,
        operation: Callable[[RuntimeJob], RuntimeJob],
        event: _CommitEvent,
        *,
        counter: CallCounter | None = None,
    ) -> None:
        """把任务进度和整棵树消耗的次数一起保存，恢复子任务时就不会重新分配次数。"""

        operation_on_tree = partial(update_job, reference=reference, operation=operation, counter=counter)
        await self._change(operation_on_tree, event)

    async def run(self) -> RuntimeSnapshot:
        """从根任务继续执行，返回最近一次确认保存的快照。

        另一次 run 尚未退出时抛出 RuntimeError，防止两个调用方同时推进同一份计划。
        若引擎空闲但根任务已经暂停或结束，则直接返回快照，交由应用决定是否核实结果。

        嵌套调用在派发前检查发起它的那一轮和分支。分支一旦确认关闭，其他任务就能继续。
        独立日志中仍待确认的保存由原分支核实，不会改变根任务后来遇到的错误。
        运行中的子任务传出 RuntimeExecutionInterrupted 时，引擎立即停止派发，即使异常组还包含
        其他请求的取消。子任务传出运行时超时或只含这类超时的异常组时，同样会停止派发。
        无需合并其他中断时，调用方收到原异常组。
        登记后的授权检查要求整轮停止时，先停止派发，再用剩余时间补记请求尚未发出。若只是嵌套查询
        超时且没有待核实的调用，应用可在原期限和剩余次数内继续。回调未能按时返回时，即使在
        等待另一个任务清理，也会报告其中最早发生的运行时超时。
        内层保存中断且回调到期时，原调用链上仍在运行的各层引擎都会停止派发。若回调按时处理
        并返回，该错误不再影响后续调用。
        若要停止整轮，请取消等待 run 的任务。直接取消回调内部的任务要等引擎观察到取消后才影响其他任务。

        先收到应用取消时，不启动到期收尾。若本轮或上层已确认到期，后续取消不会中断收尾。
        分支关闭后，即使整轮随即退出，引擎也只向同一工作任务发送一次取消。最后一个工作任务退出后，
        调度等待、获取锁和保存整棵树的阻塞记录共用一秒，提交确认也计入其中。
        只因上层时限停止时，若祖先任务仍可运行，允许安全重试的调用留待下次运行重新检查。
        应用取消时，run 只传出收到的首个 CancelledError，即使驱动在收尾时又报告存储错误。
        任务组转发或多次取消重叠时，asyncio 可能省略消息。取消等待后，已发出的请求或保存仍可能生效。
        日志在确认阻塞记录前自行中断等待时，报告 journal_commit_unknown。
        日志正常返回即确认提交，随后单独取消保存任务不会撤回确认。若确认最终结果时已到期，
        本次运行会报告超时。重读已完成的快照即可取得结果，无需重新派发。
        若日志失去写入权或提交未获确认，请等原执行者和后台写入结束，重读进度后用新引擎恢复。
        """
        if self._run is not None:
            raise RuntimeError("runtime_already_running")
        if self._journal_error is not None:
            raise RuntimeExecutionInterrupted(self._journal_error)
        root = self.snapshot.job(self.snapshot.root_ref)
        if root.status is not JobStatus.RUNNING:
            return self.snapshot
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("runtime_task_required")
        run = self._run = _Run(self, owner)
        try:
            with run.timing(run.budget):
                self._remaining()
                await self._run_workers(root.job_ref, run)
            return self.snapshot
        finally:
            self._run = None
            run.close()

    async def _run_workers(self, reference: str, run: _Run) -> None:
        """停止派发后先回收工作任务。已确认的写入、超时原因和应用取消各自保留。"""
        stop: BaseException | None = None
        try:
            # 即使工作任务同步完成，入口也要接收已经发来的取消。根任务退出后可能还要等待补记。
            worker = self._start_worker(reference)
            while True:
                await asyncio.wait((worker, run.wakeup, run.limit.expired), return_when=asyncio.FIRST_COMPLETED)
                if run.interruption is not None:
                    raise run.interruption
                if run.stopping_job is not None:
                    worker = self._workers[run.stopping_job]
                if worker.done():
                    worker.result()
                    break
                if run.limit.expired.done():
                    break
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError) and run.cancelling():
                run.cancellation = error
            else:
                stop = error
        finally:
            # 首次停止决定是否需要收尾。此后收到的应用取消只改变交给调用方的结果。
            run.stopped = run.stop() or "cancelled"
            run.cancel_workers()
            workers = tuple(self._workers.values())
            if run.parent and isinstance(run.parent[0], _Window) and run.parent[0].owner is not run.owner:
                run.parent[0].release(run)
            try:
                await run.drain(workers)
            finally:
                self._workers.clear()
            if run.stopped == "expired":
                # 先把最早的超时告知上层。即使应用随后取消，已经确认的到期仍须收尾。
                timeout = run.timeout()
                if stop is None or isinstance(stop, RuntimeBudgetExhausted):
                    stop = timeout
                await self._finish_deadline(run)

        # 应用只收到入口的首次取消。其余情况先报告影响恢复的提交异常，再传出原停止原因。
        if run.cancellation is not None:
            raise run.cancellation
        if (failure := run.report(stop)) is not None:
            raise failure
        if stop is not None:
            raise stop

    async def _finish_deadline(self, run: _Run) -> None:
        """先检查本日志的提交资格。不能依据其他日志的异常推断本次保存是否成功。"""
        if self._journal_error is not None:
            # 存储错误已随中断传出。若只是等待被打断，到期时也须说明本次保存没有得到确认。
            if run.unconfirmed is not None:
                run.record(unknown_commit(run.unconfirmed))
            return
        # 上层先到期时，操作自身的时限也可能在工作任务退出期间耗尽。
        expired = run.overdue(run.budget)
        # 只因上层时限停止时，允许安全重试的调用可以留待下一轮。收尾时还会检查祖先是否关闭。
        pending = {
            job.job_ref: record for job in self.snapshot.jobs
            if (record := unconfirmed_call(job)) is not None and (expired or not record.retry_safe)
        }
        if not pending:
            return
        # 只有工作任务尚未启动就被取消时，才需要在这里确定收尾期限。
        budget = run.finalization or ExecutionBudget.after(_FINALIZATION_SECONDS)
        saving = asyncio.create_task(self._save_blocked(pending, budget))
        await run.drain((saving,))
        # 未获确认的提交由保存方报告。单独取消保存任务不能改写入口的停止原因。
        if saving.cancelled():
            return
        try:
            saving.result()
        except RuntimeExecutionInterrupted as error:
            run.record(error)

    async def _save_blocked(self, pending: dict[str, CallRecord], budget: ExecutionBudget) -> None:
        """等锁后重新核对原尝试。排队、等锁和整棵树的阻塞记录共用同一截止时间。"""
        loop = asyncio.get_running_loop()
        # 定时器和日志共用同一段剩余时间，日志无需再受已经到期的上层时限约束。
        with _finalization_budget(budget) as saving:
            try:
                deadline = loop.time() + budget.remaining()
                timer = asyncio.timeout_at(deadline)
                async with timer, self._lock:
                    # 等锁期间可能已有回执。先核对原尝试，再从最深处记录随父任务一起阻塞的调用。
                    roots = {ref for ref, original in pending.items()
                             if unconfirmed_call(self.snapshot.job(ref)) == original}
                    for job in reversed(closing_jobs(self.snapshot, roots)):
                        if (record := unconfirmed_call(job)) is None:
                            continue
                        proposed = update_job(self.snapshot, reference=job.job_ref, operation=block_unknown)
                        event = tool_event(ToolEventKind.BLOCKED, job.job_ref, record)
                        # 同步写入期间定时器无法运行。到期后不再提交，最后一笔返回后也要核对时间。
                        if loop.time() >= deadline:
                            raise TimeoutError
                        await self._commit(proposed, event)
                    if loop.time() >= deadline:
                        raise TimeoutError
            except (TimeoutError, asyncio.CancelledError) as error:
                # 处理过任务组错误后，定时器到期也可能传出取消。以本次计时结果区分日志自行中断的等待。
                if isinstance(error, asyncio.CancelledError) and not timer.expired():
                    if saving.unconfirmed is not None:
                        raise unknown_commit(saving.unconfirmed)
                    raise
                # 收尾本身超时，若上层同时在停止，还要让它知道这笔事务没有获得确认。
                if self._run is not None and self._run.parent_stop() and saving.unconfirmed is not None:
                    self._run.unconfirmed = saving.unconfirmed
                raise RuntimeExecutionInterrupted("deadline_finalization_timeout") from error

    def _start_worker(self, reference: str) -> asyncio.Task[None]:
        """创建工作任务，失败时关闭尚未调度的协程。run 负责等待所有工作任务退出。"""
        self._check_dispatch(self.snapshot.job(reference))
        run = self._run
        assert run is not None

        child = reference != self.snapshot.root_ref

        async def work() -> None:
            try:
                with run.bind(reference):
                    await self._work(reference)
            except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
                # 等到完成回调再通知时，其他任务可能已经恢复并派发了下一笔请求。
                if child:
                    run.child_stopped(reference, error)
                raise
            finally:
                # 最后退出的工作任务确定收尾期限。入口和保存任务排队都要计时。
                run.finalization = ExecutionBudget.after(_FINALIZATION_SECONDS)

        operation = work()
        try:
            worker = asyncio.create_task(operation, name="agent-" + reference)
        except BaseException:
            operation.close()
            raise
        self._workers[reference] = worker
        if child:
            worker.add_done_callback(partial(run.child_done, reference))
        return worker

    async def _block_unknown(self, reference: str, record: CallRecord) -> None:
        """在阻塞事件中指明需要向服务核实的是哪一次尝试。"""
        await self._job_change(reference, block_unknown, tool_event(ToolEventKind.BLOCKED, reference, record))

    async def _work(self, reference: str) -> None:
        """按最后确认的进度判断哪些错误能在本任务结算，保存失败则直接交给入口处理。"""
        try:
            await self._loop(reference)
            return
        except RuntimeJobClosed:
            return
        except (Exception, BaseExceptionGroup) as error:
            pending = unconfirmed_call(self.snapshot.job(reference))
            with self._handle_failure(reference, error, pending=pending) as status:
                if status is None:
                    raise
            if pending is not None:
                return await self._block_unknown(reference, pending)
            reason = str(error) if status is JobStatus.BLOCKED else _failure_reason(error)
        # 退出异常处理后再提交，避免把保存失败记成另一次任务失败。
        await self._job_change(
            reference, partial(replace, status=status, reason=reason),
            RuntimeEvent("job_" + status.value, reference),
        )

    async def _loop(self, reference: str) -> None:
        """先确认父任务能够继续，再恢复它的直属子任务。运行期间新增的子任务由委派方启动。"""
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
                # 无法确认普通请求或修订请求的结果。保留请求标记，防止恢复时自动重发。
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
                # 单项操作成功时应已随回执结束任务。不能把拒绝或缺少结束状态解释为成功。
                raise RuntimeExecutionInterrupted("tool_not_completed")
            if job.incomplete_output:
                await self._job_change(reference, record_truncation, RuntimeEvent("model_incomplete", reference))
                continue
            if (candidate := answer_candidate(job)) is not None:
                with _worker_callback():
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
        """预检通过后才登记请求。此后即使授权失败也要计次。若工具发生变化，须先确认原请求尚未发出才能重新构建。"""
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
            """用锁内更新后的共享计数决定是否保存正文，防止两个并发任务同时占用最后一个名额。"""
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
            # 登记会清空上一轮的调用记录。检查权限和重新选择工具时都要用登记后的同一份任务。
            current = self.snapshot.job(reference)
            await self._authorize(current)
            changed = selected != self._model_definitions(current)
        except (Exception, BaseExceptionGroup) as error:
            # 模型尚未收到请求。补记未派发也可能超时，不能因此丢失权限检查期间的提交异常。
            with self._handle_failure(reference, error):
                await self._job_change(
                    reference, partial(replace, model_inflight=False),
                    _model_failure(reference, dispatched=False, reason=_MODEL_NOT_DISPATCHED),
                )
            raise
        try:
            if changed:
                raise ModelRequestChanged("tool_selection_changed")
            self._check_dispatch(job)
            with _worker_callback(), bind_model_content(partial(self._receive_content, job)):
                turn = await model.generate_turn(request)
            if turn.message.tool_calls and turn.finish_reason != "stop":
                raise ModelUnavailable("model_result_unknown")
            calls = plan_calls(job, request, turn.message.tool_calls, selected)
            if isinstance(request, StructuredModelRequest) and turn.finish_reason == "stop":
                # 先确认完整回答是严格的 JSON 对象，再保存正文。字段是否符合 Schema 由模型适配器检查。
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
        """保存失败步骤和下一轮需要修订的状态，让原草稿与修订请求在恢复后仍能对应。"""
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
        """准备模型请求时核对全部候选工具。执行时只需重新检查本次调用对应的处理器。"""
        return tuple(spec for spec in self._allowed_tools(job) if self._dispatcher.current_binding(spec) is not None)

    def _allowed_tools(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按任务权限和委派限制筛选工具。是否提供原文读取工具取决于本轮有哪些消息被折叠。"""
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
        """原计划已禁止重试时无需再查目录。只有新旧策略都允许，才能重试结果未知的调用。"""
        if record is None or (record.unresolved and not record.retry_safe):
            return None, False
        selected = self._selected(job, record)
        retry_safe = (record.retry_safe and selected is not None
                      and selected.retry_safe(record.call.arguments_json, operation_id=record.operation_id))
        return selected, retry_safe

    def _selected(self, job: RuntimeJob, record: CallRecord) -> ToolSpec | None:
        """已经创建的子任务不再占用新名额。其余调用必须仍在当前任务可用的工具范围内。"""
        tool = record.call.tool_ref
        if (tool == _DELEGATE.tool_ref and record.execution_ref is not None
                and self._delegated_child(job, record.reference) is not None):
            return _DELEGATE
        return next((spec for spec in self._allowed_tools(job) if spec.tool_ref == tool), None)

    def _delegated_child(self, parent: RuntimeJob, execution_ref: str) -> RuntimeJob | None:
        """用稳定的执行标识找回上次委派创建的子任务，避免一次委派生成多个子任务。"""
        return next((job for job in self.snapshot.jobs
                     if job.parent_ref == parent.job_ref and job.created_by_call_ref == execution_ref), None)

    async def _reject(self, job: RuntimeJob, record: CallRecord, issue: Rejection, *,
                      started: CallRecord | None = None) -> None:
        """拒绝重试无法说明原请求是否生效。首次登记前被拒绝时，才需随回执一起计次。"""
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
        """登记前先校验输入。等待提交期间权限或工具目录可能变化，因此执行前还要重新检查。"""
        reference = job.job_ref
        with _worker_callback():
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
        except (Exception, BaseExceptionGroup) as error:
            # 只能确认这一次没有执行处理器，不能据此排除更早的请求已经生效。
            if not record.unresolved:
                unsent = replace(started, absent_through=started.attempts)
                with self._handle_failure(reference, error):
                    await self._job_change(
                        reference, partial(replace_call, previous=started, updated=unsent),
                        tool_event(ToolEventKind.NOT_DISPATCHED, reference, unsent),
                    )
            raise
        if not isinstance(binding, ToolBinding):
            await self._reject(job, record, binding, started=started)
            return
        # 处理器可能先完成写入，随后才抛出权限错误。此时仍需保留记录，供应用核实。
        self._check_dispatch(job)
        with _worker_callback():
            result = await binding.execute(job, call)
        await self._authorize(self.snapshot.job(reference))
        completed = replace(started, result=result)
        await self._job_change(
            reference, partial(replace_call, previous=started, updated=completed),
            tool_event(ToolEventKind.COMPLETED, reference, completed),
        )

    async def _read_context(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """只读取当前任务的原文。_call 在执行前后检查权限，分页不会延长任务期限或增加可用次数。"""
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
        """先保存子任务再启动它，重试时才能找到原任务。子任务沿用父任务的权限限制和共享预算。"""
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
        """读取子任务进度或等它结束。等待受共享期限限制，但不占用模型的并发名额。"""
        arguments = read_json_object(call.arguments_json)
        reference = arguments.get("job_ref")
        child = next(
            (job for job in self.snapshot.jobs if job.job_ref == reference and job.parent_ref == parent.job_ref), None
        )
        if set(arguments) != {"job_ref"} or child is None:
            return ToolResult("该子任务引用不属于当前任务。", rejected=True)
        worker = self._workers.get(child.job_ref)
        if call.tool_ref == _WAIT.tool_ref and child.status is JobStatus.RUNNING and worker is not None:
            with suppress(TimeoutError):
                await wait_for(asyncio.shield(worker), timeout=self._remaining())
            # 等待后先确认父任务还能继续，再为它查询子任务的访问权限。
            self._check_dispatch(parent)
            child = self.snapshot.job(child.job_ref)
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
