"""在一次执行内共享绝对截止，外呼使用原剩余额度，不改变模型输入或配置身份。"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

from dawnray_runtime.errors import RuntimeBudgetExhausted


class ExecutionBudgetExhausted(TimeoutError):
    """原业务预算耗尽。与具体实现抛出的 TimeoutError 保持可区分。"""


@dataclass(frozen=True, slots=True)
class ExecutionBudget:
    """消息或模型批次的单调时钟截止。零额度不得创建新的外呼。"""

    deadline: float

    def remaining(self, ceiling: float = float("inf")) -> float:
        """返回原剩余预算与传输上限中较小者。"""
        remaining = min(ceiling, self.deadline - monotonic())
        if remaining <= 0:
            raise ExecutionBudgetExhausted("原执行预算已耗尽")
        return remaining


_current_budget: ContextVar[ExecutionBudget | None] = ContextVar("execution_budget", default=None)


@contextmanager
def bind_execution_budget(budget: ExecutionBudget) -> Iterator[ExecutionBudget]:
    """嵌套调用只能缩短原单调截止。子任务继承，退出后恢复调用方上下文。"""
    parent = _current_budget.get()
    if parent is not None and parent.deadline < budget.deadline:
        budget = parent
    token = _current_budget.set(budget)
    try:
        yield budget
    finally:
        _current_budget.reset(token)


def remaining_execution_seconds(ceiling: float) -> float:
    """外部执行适配器消费已绑定预算。独立工具调用沿用其原传输上限。"""
    budget = _current_budget.get()
    return ceiling if budget is None else budget.remaining(ceiling)


@asynccontextmanager
async def execution_window(limit: float | None = None, *, reason: str = "deadline_exhausted") -> AsyncIterator[None]:
    """读取、核实和交付共享上层截止。仅将本窗口耗尽转换为预算错误。"""
    budget = _current_budget.get() if limit is None else ExecutionBudget(monotonic() + limit)
    if budget is None:
        yield
        return
    try:
        with bind_execution_budget(budget) as active:
            timeout = asyncio.timeout(active.remaining())
            try:
                async with timeout:
                    yield
                    active.remaining()
            except TimeoutError:
                if timeout.expired():
                    raise RuntimeBudgetExhausted(reason) from None
                raise
    except ExecutionBudgetExhausted:
        raise RuntimeBudgetExhausted(reason) from None
