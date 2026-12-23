"""嵌套调用沿用发起方的停止信号。每份日志独立确认提交，只有同一次停止的恢复信息才会合并。"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from dawnray_runtime.errors import RuntimeExecutionInterrupted

type Stop = Literal["expired", "cancelled", "closed"]
type _Origin = tuple["Scope", str | None]
_current: ContextVar[_Origin | None] = ContextVar("execution_origin", default=None)

_PRIORITY = {"journal_commit_unknown": 3, "journal_stale_writer": 2, "deadline_finalization_timeout": 1}


def interruptions(error: BaseException) -> Iterator[RuntimeExecutionInterrupted | asyncio.CancelledError]:
    """任务组只改变异常的包装。判断是否要停止和汇总恢复信息时，查看同一组中断。"""
    if isinstance(error, (RuntimeExecutionInterrupted, asyncio.CancelledError)):
        yield error
    elif isinstance(error, BaseExceptionGroup):
        for cause in error.exceptions:
            yield from interruptions(cause)


@dataclass(slots=True, eq=False)
class Scope:
    """每次运行和限时等待各有自己的退出位置。子调用记住发起它的那一轮和分支。"""

    parent: _Origin | None = field(default_factory=_current.get)
    owner: asyncio.Task | None = None
    journal_only: bool = False
    stopped: Stop | None = None
    failure: RuntimeExecutionInterrupted | None = None
    unconfirmed: asyncio.CancelledError | None = None

    def stop(self, job: str | None = None) -> Stop | None:
        """上层定时器会取消下层等待。先查明停止原因，再决定是否需要到期收尾。"""
        return self.stopped or self.parent_stop()

    def parent_stop(self) -> Stop | None:
        """先按原分支判断停止原因。补记和到期收尾期间，只有日志传输可以使用剩余时间。"""
        if self.parent is None:
            return None
        parent, job = self.parent
        return parent.stop(job) or ("expired" if parent.journal_only else None)

    @contextmanager
    def bind(self, job: str | None = None) -> Iterator[None]:
        """在限时操作和工作任务中保留来源，离开后还原调用者。"""
        token = _current.set((self, job))
        try:
            yield
        except asyncio.CancelledError:
            # 等待方可能重新构造取消异常。只有取消传出这次回调，才把未确认的保存交给上层。
            if self.unconfirmed is not None and self.parent and self.parent_stop() != "closed":
                self.parent[0].unconfirmed = self.unconfirmed
            raise
        finally:
            _current.reset(token)

    def record(self, error: BaseException) -> None:
        """合并同一次停止中需要应用核实的提交中断。"""
        for failure in interruptions(error):
            if isinstance(failure, RuntimeExecutionInterrupted):
                self._merge(failure)

    def _merge(self, error: RuntimeExecutionInterrupted) -> None:
        """首要异常保留原始原因，其他恢复动作各提示一次。"""
        primary = self.failure
        if primary is None or primary is error:
            self.failure = error
            return
        if _PRIORITY.get(str(error), 0) > _PRIORITY.get(str(primary), 0):
            primary, error = error, primary
            self.failure = primary
        for note in (str(error), *getattr(error, "__notes__", ())):
            if note != str(primary) and note not in getattr(primary, "__notes__", ()):
                primary.add_note(note)

    def report(self, stop: BaseException | None = None) -> RuntimeExecutionInterrupted | None:
        """只有同时出现其他中断才拆分原异常组。单独核实到期时，仍向调用方报告原超时。"""
        if stop is not None and (self.failure is not None or self.unconfirmed is not None or self.parent_stop()):
            self.record(stop)
        if self.failure is not None and self.unconfirmed is not None:
            self._merge(unknown_commit(self.unconfirmed))
        return self.failure

    def close(self) -> None:
        """独立任务仍须遵守原期限，但不必保留原调用者和它的异常。"""
        self.owner = None
        failure, unconfirmed = self.failure, self.unconfirmed
        self.failure = self.unconfirmed = None
        if self.parent is None or (failure is None and unconfirmed is None):
            return
        # 已关闭分支自行核实提交，不能把它的错误并入根任务稍后发生的中断。
        if self.parent_stop() in ("cancelled", "expired"):
            parent, _ = self.parent
            if failure is not None:
                parent.record(failure)
            if unconfirmed is not None:
                parent.unconfirmed = unconfirmed


def current_scope() -> Scope | None:
    """返回发起本次调用的执行范围。"""
    origin = _current.get()
    return origin[0] if origin else None


def current_stop() -> Stop | None:
    """在授权、查询和派发前后使用同一份执行资格。"""
    origin = _current.get()
    return origin[0].stop(origin[1]) if origin else None


def unknown_commit(error: BaseException) -> RuntimeExecutionInterrupted:
    """等待中断保留原始原因，不能据此推定事务已回滚。"""
    failure = RuntimeExecutionInterrupted("journal_commit_unknown")
    failure.__cause__ = error
    return failure


@contextmanager
def journal_commit(caller: Scope | None) -> Iterator[None]:
    """提交异常由发起保存的运行或回调处理。取消只说明本次等待没有拿到确认。"""
    try:
        yield
    except (Exception, asyncio.CancelledError, BaseExceptionGroup) as error:
        # 驱动可能把存储错误与取消一并抛出。保留系统退出等信号。
        if isinstance(error, BaseExceptionGroup) and error.split((Exception, asyncio.CancelledError))[1] is not None:
            raise
        failure = error
        if isinstance(error, asyncio.CancelledError):
            if scope := current_scope():
                scope.unconfirmed = error
        elif not isinstance(error, RuntimeExecutionInterrupted):
            failure = unknown_commit(error)
        # 先告知发起保存的回调。其他分支可能先于等待确认的任务恢复并准备发出请求。
        if caller is not None:
            caller.record(failure)
        if failure is error:
            raise
        raise failure
