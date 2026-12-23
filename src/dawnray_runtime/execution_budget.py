"""将同一个截止时间传给嵌套调用，避免每一层等待都重新获得完整的执行时间。"""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import Any

from dawnray_runtime._execution_control import Scope, Stop, current_scope, current_stop
from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted


class ExecutionBudgetExhausted(TimeoutError):
    """整轮执行时间已用完，调用方可据此与外部服务自身抛出的 TimeoutError 区分。"""


@dataclass(frozen=True, slots=True)
class ExecutionBudget:
    """用单调时钟记录截止时间，确保系统时间调整不会延长本轮等待。"""

    deadline: float

    @classmethod
    def after(cls, seconds: float) -> "ExecutionBudget":
        """用计算剩余时间的同一单调时钟，将相对时限换算成截止时间。"""
        return cls(monotonic() + seconds)

    def remaining(self, ceiling: float = float("inf")) -> float:
        """返回本次最多还能等待的秒数。传输时限更短时以它为准，已到期则阻止新的调用。"""
        remaining = min(ceiling, self.deadline - monotonic())
        if remaining <= 0:
            raise ExecutionBudgetExhausted("原执行预算已耗尽")
        return remaining


_current_budget: ContextVar[ExecutionBudget | None] = ContextVar("execution_budget", default=None)


@contextmanager
def bind_execution_budget(budget: ExecutionBudget) -> Iterator[ExecutionBudget]:
    """嵌套操作只能缩短已有时限。独立任务即使晚于调用方退出，也仍受原期限约束。"""
    parent = _current_budget.get()
    if parent is not None and parent.deadline < budget.deadline:
        budget = parent
    token = _current_budget.set(budget)
    try:
        yield budget
    finally:
        _current_budget.reset(token)


class _Deadline:
    """同一个截止点只登记一次唤醒。最后一个等待者退出后才撤销计时。"""

    def __init__(self, budget: ExecutionBudget, reason: str) -> None:
        self.budget = budget
        self.reason = reason
        loop = asyncio.get_running_loop()
        self.expired: asyncio.Future[None] = loop.create_future()
        self.timer = loop.call_later(max(0, budget.deadline - monotonic()), self.expired.set_result, None)
        self.users = 0

    def signalled(self, error: asyncio.CancelledError) -> bool:
        """只识别当前时限发出的通知。应用可以使用任意取消消息，也可以不传消息。"""
        return bool(error.args) and error.args[0] is self


async def _wait_for_cleanup(tasks: tuple[asyncio.Future, ...], limit: _Deadline | None,
                            first: asyncio.CancelledError | None = None) -> asyncio.CancelledError | None:
    """回收任务时不再转发取消。优先保留最先收到的应用取消，只有内部到期通知可以被替换。"""
    pending = asyncio.gather(*tasks, return_exceptions=True)
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError as error:
            if first is None or (limit is not None and limit.signalled(first)):
                first = error
    return first


def _timeout(deadline: float, reason: str) -> RuntimeBudgetExhausted:
    """只共享到期事实。每次抛出独立的异常，清理异常栈不会影响其他任务。"""
    error = RuntimeBudgetExhausted(reason)
    error._deadline = deadline
    return error


def _snapshot_timeout(reason: str = "deadline_exhausted") -> RuntimeBudgetExhausted:
    """系统时间可能先于定时器到期。以本次检查发现到期的时刻参与比较。"""
    deadline = monotonic()
    scope = current_scope()
    if isinstance(scope, _Window):
        scope.remember(deadline, reason)
    elif isinstance(scope, _TimedScope):
        scope.note_timeout((deadline, reason))
    return _timeout(deadline, reason)


def _remaining_operation(seconds: float) -> float:
    """快照先到期时报告操作超时，仍有时间时再按上层时限约束本次等待。"""
    if seconds <= 0:
        raise _snapshot_timeout()
    return remaining_execution_seconds(seconds)


def _only_timeouts(error: BaseException) -> bool:
    """只合并运行时实际触发的超时。应用异常和配额耗尽仍按原样传出。"""
    if isinstance(error, BaseExceptionGroup):
        return all(_only_timeouts(child) for child in error.exceptions)
    return isinstance(error, RuntimeBudgetExhausted) and error._deadline is not None


class _TimedScope(Scope):
    """引擎和授权等限时操作共用较早的期限。已经离开上层的任务仍遵守原截止点。"""

    limit: _Deadline
    first_timeout: tuple[float, str] | None = None

    def overdue(self, budget: ExecutionBudget | None = None) -> bool:
        """只认所查期限的通知。同步工作可能推迟通知，还要核对单调时钟。"""
        budget = budget or self.limit.budget
        return (budget is self.limit.budget and self.limit.expired.done()) or monotonic() >= budget.deadline

    def remember(self, deadline: float, reason: str) -> None:
        """只记录早于自身期限的超时。回调按时返回时，这条记录随回调结束。"""
        first = self.first_timeout[0] if self.first_timeout else self.limit.budget.deadline
        if deadline < first:
            self.first_timeout = deadline, reason

    def note_timeout(self, expiry: tuple[float, str] | None = None) -> tuple[float, str]:
        """内层的超时先交给直接等待它的回调，避免影响同一轮的其他调用。"""
        expiry = expiry or self.first_timeout or (self.limit.budget.deadline, self.limit.reason)
        if self.parent and isinstance(self.parent[0], _Window):
            self.parent[0].remember(*expiry)
        return expiry

    def timeout(self) -> RuntimeBudgetExhausted:
        """按最早到期的时限报告原因。"""
        return _timeout(*self.note_timeout())

    def watch(self, window: "_Window", *, done: bool = False) -> None:
        """沿发起分支通知各层引擎。回调退出时沿原路撤销观察。"""
        if self.parent and isinstance(self.parent[0], _TimedScope):
            self.parent[0].watch(window, done=done)

    @contextmanager
    def timing(self, budget: ExecutionBudget, reason: str = "deadline_exhausted") -> Iterator[None]:
        """相同截止点共用一次通知。内层调用结束后，外层仍按自己的原期限继续。"""
        parent = self.parent[0] if self.parent else None
        with bind_execution_budget(budget) as effective:
            inherited = parent.limit if isinstance(parent, _TimedScope) and parent.limit.budget is effective else None
            # 独立任务可能在调用方返回后才开始。计时器已经撤销时，仍沿用原截止点和原因。
            if inherited is not None and inherited.users:
                self.limit = inherited
            else:
                self.limit = _Deadline(effective, inherited.reason if inherited else reason)
            self.limit.users += 1
            waiting = parent.delegate(self) if isinstance(parent, _Window) else nullcontext()
            try:
                with waiting, self.bind():
                    yield
            finally:
                self.limit.users -= 1
                if not self.limit.users:
                    self.limit.timer.cancel()


class _Window(_TimedScope):
    """一次回调内的中断只影响这次等待。工作任务由引擎停止，另设期限的回调自行接收到期通知。"""

    def __init__(self, waiting: asyncio.Future[None] | None = None) -> None:
        super().__init__()
        self.waiting = waiting
        self.cancels_at_expiry = 0
        self.waiters: set[Scope] = set()

    def cancelled(self) -> bool:
        """入口的等待先于回调收到取消，派发和到期通知都要看同一个等待结果。"""
        return self.waiting is not None and self.waiting.cancelled()

    def stop(self, job: str | None = None) -> Stop | None:
        return super().stop(job) or ("cancelled" if self.cancelled() else None)

    def record(self, error: BaseException) -> None:
        """回调可以处理局部错误。先让引擎知道这次中断，派发前再检查回调的期限。"""
        if isinstance(error, asyncio.CancelledError):
            # 保存方只确认等待被打断。按时返回的回调可以自行核实这笔提交。
            self.unconfirmed = error
        else:
            super().record(error)
        if self.failure is not None or self.unconfirmed is not None:
            self.watch(self)

    def close(self) -> None:
        if self.failure is not None or self.unconfirmed is not None:
            self.watch(self, done=True)
        super().close()

    @contextmanager
    def delegate(self, child: _TimedScope) -> Iterator[None]:
        """调用链内只中断一次。独立任务若能自行接收到期通知，上层仍可同时清理。"""
        independent = isinstance(child, _Window) and (
            child.waiting is not None or (child.owner is not self.owner and child.limit is self.limit)
        )
        if self.owner and not independent:
            self.waiters.add(child)
        try:
            yield
        except (RuntimeExecutionInterrupted, BaseExceptionGroup) as error:
            # 外层可能在等待链传递异常时到期。只有这次回调未能按时结束，才用它报告中断。
            self.record(error)
            raise
        finally:
            self.release(child)

    def release(self, child: Scope) -> None:
        """下层已能独立收尾或已经退出。上层可以处理自己的到期通知，不必等待资源释放。"""
        if child in self.waiters:
            self.waiters.remove(child)
            if self.owner and not self.waiters and self.limit.expired.done():
                asyncio.get_running_loop().call_soon(self.expire, self.limit.expired)

    def expire(self, _: asyncio.Future) -> None:
        """同一条调用链只中断最内层的等待。"""
        if self.owner is None or self.cancelled():
            return
        self.note_timeout()
        if self.stopped or self.waiters:
            return
        self.stopped = "expired"
        self.owner.cancel(self.limit)
        self.cancels_at_expiry = self.owner.cancelling()


async def _timed[T](call: Callable[[], Coroutine[Any, Any, T]], limit: float | None = None,
                    reason: str = "deadline_exhausted") -> T:
    """入口只等回调退出。取消会立即撤销等待，回调内部的任务组不会改变入口的取消状态。"""
    budget = _current_budget.get() if limit is None else ExecutionBudget.after(limit)
    assert budget is not None
    # 入口直接等待这个 Future。cancel() 会立即取消等待，即使回调已经排在入口前面。
    waiting = asyncio.get_running_loop().create_future()
    scope = _Window(waiting)

    async def invoke() -> T:
        with _window(scope, budget, reason):
            return await call()

    def finished(_: asyncio.Task) -> None:
        if not waiting.cancelled():
            waiting.set_result(None)

    task = asyncio.create_task(invoke())
    task.add_done_callback(finished)
    try:
        await waiting
    except asyncio.CancelledError as error:
        # 等待已取消，定时器不再发送通知。若到期通知已经送出，只等清理结束。
        outer = scope.parent[0] if scope.parent and isinstance(scope.parent[0], _Window) else None
        if not scope.stopped:
            task.cancel()
        cancellation = await _wait_for_cleanup((task,), outer.limit if outer else None, error)
        assert cancellation is not None
        raise cancellation
    return task.result()


@contextmanager
def _worker_callback() -> Iterator[None]:
    """把嵌套提交的结果留到本次回调返回。工作任务已经受引擎的期限和取消约束。"""
    scope = _Window()
    assert scope.parent and isinstance(scope.parent[0], _TimedScope)
    parent = scope.parent[0]
    scope.limit = parent.limit
    try:
        with scope.bind():
            yield
    finally:
        if scope.first_timeout and scope.stop() == "expired":
            parent.remember(*scope.first_timeout)
        scope.close()


@contextmanager
def _finalization_budget(budget: ExecutionBudget) -> Iterator[Scope]:
    """只在等待收尾提交时临时替换业务时限，退出后恢复原上下文。"""
    scope = Scope(parent=None, journal_only=True)
    token = _current_budget.set(budget)
    try:
        with scope.bind():
            yield scope
    finally:
        _current_budget.reset(token)
        scope.close()


def remaining_execution_seconds(ceiling: float) -> float:
    """返回传输上限内可用的时间。上层已经停止时，即使仍有时间也不能继续业务。"""
    stop = current_stop()
    if stop == "expired":
        raise ExecutionBudgetExhausted("原执行预算已耗尽")
    if stop:
        raise asyncio.CancelledError
    budget = _current_budget.get()
    return ceiling if budget is None else budget.remaining(ceiling)


@asynccontextmanager
async def execution_window(limit: float | None = None, *, reason: str = "deadline_exhausted") -> AsyncIterator[None]:
    """约束当前任务内的等待。到期时先保留影响恢复的中断，再报告超时原因。

    清理应有界，不应依赖外层退出。应用回调由 _timed 单独等待，以免任务组清理也改变入口的取消状态。
    """
    budget = _current_budget.get() if limit is None else ExecutionBudget.after(limit)
    if budget is None:
        yield
        return
    with _window(_Window(), budget, reason):
        yield


@contextmanager
def _window(scope: _Window, budget: ExecutionBudget, reason: str) -> Iterator[None]:
    """在实际执行回调的任务内结算超时和提交结果，退出后调用方才会恢复。"""
    owner = asyncio.current_task()
    if owner is None:
        raise RuntimeError("runtime_task_required")
    scope.owner = owner
    try:
        with scope.timing(budget, reason):
            scope.limit.expired.add_done_callback(scope.expire)
            try:
                remaining_execution_seconds(float("inf"))
                yield
                remaining_execution_seconds(float("inf"))
                return
            except ExecutionBudgetExhausted:
                pass
            except Exception as error:
                if not scope.overdue():
                    # 回调按时结束，只有确实传出的超时才影响上一层。
                    if scope.first_timeout is not None and _only_timeouts(error):
                        scope.note_timeout()
                    raise
                if scope.failure is not None:
                    # 清理时的普通错误不能掩盖已知的提交中断。另一笔提交失败时合并恢复信息。
                    scope.record(error)
                elif not _only_timeouts(error):
                    raise
            except asyncio.CancelledError as error:
                if scope.stopped != "expired" or not scope.limit.signalled(error):
                    raise
                # 取消等待中的查询也会进入清理，不一定增加当前任务的取消计数。
                if isinstance(error.__context__, asyncio.CancelledError):
                    raise error.__context__ from None
                # 只有同一任务直接等待时，才需处理两个取消只递送了到期通知的情况。
                # 独立回调的取消由入口接收，回调内部的任务组也可能使取消计数增加。
                if scope.waiting is None and owner.cancelling() > scope.cancels_at_expiry:
                    raise asyncio.CancelledError from None
            finally:
                scope.limit.expired.remove_done_callback(scope.expire)
            # 在交还上层之前确定本次结果，避免等待链将中断覆盖成另一次超时。
            if (failure := scope.report()) is not None:
                raise failure
            raise scope.timeout()
    finally:
        if scope.stopped == "expired":
            owner.uncancel()
        scope.close()
