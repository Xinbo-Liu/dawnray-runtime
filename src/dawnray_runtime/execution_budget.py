"""在一次执行内共享绝对截止，外呼使用原剩余额度，不改变模型输入或配置身份。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic


class ExecutionBudgetExhausted(TimeoutError):
    """原业务预算耗尽。与具体实现抛出的 TimeoutError 保持可区分。"""


@dataclass(frozen=True, slots=True)
class ExecutionBudget:
    """消息或模型批次的单调时钟截止。零额度不得创建新的外呼。"""

    deadline: float

    def remaining(self, ceiling: float) -> float:
        """返回原剩余预算与传输上限中较小者。"""
        remaining = min(ceiling, self.deadline - monotonic())
        if remaining <= 0:
            raise ExecutionBudgetExhausted("原执行预算已耗尽")
        return remaining


_current_budget: ContextVar[ExecutionBudget | None] = ContextVar("execution_budget", default=None)


@contextmanager
def bind_execution_budget(budget: ExecutionBudget) -> Iterator[None]:
    """嵌套调用只能缩短原单调截止。子任务继承，退出后恢复调用方上下文。"""
    parent = _current_budget.get()
    if parent is not None and parent.deadline < budget.deadline:
        budget = parent
    token = _current_budget.set(budget)
    try:
        yield
    finally:
        _current_budget.reset(token)


def remaining_execution_seconds(ceiling: float) -> float:
    """外部执行适配器消费已绑定预算。独立工具调用沿用其原传输上限。"""
    budget = _current_budget.get()
    return ceiling if budget is None else budget.remaining(ceiling)
