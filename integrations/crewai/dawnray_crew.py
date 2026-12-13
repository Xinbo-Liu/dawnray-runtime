"""在 CrewAI 工具的同步和异步入口共用同一次业务操作。"""

from collections.abc import Awaitable, Callable

from crewai.tools import BaseTool, ToolFailurePolicy
from pydantic import Field

from dawnray_runtime.execution import Authorize, Reconcile, ToolExecutor, ToolRecovery


class RecoveryTool(BaseTool):
    """宿主绑定执行器、业务身份及回调，模型只提供 args_schema 中的参数。"""

    executor: ToolExecutor = Field(exclude=True)
    scope: str = Field(exclude=True)
    key: str = Field(exclude=True)
    handler: Callable[[str, dict[str, object]], Awaitable[str]] = Field(exclude=True)
    recovery: ToolRecovery = "block_unknown"
    reconcile: Reconcile | None = Field(default=None, exclude=True)
    authorize: Authorize | None = Field(default=None, exclude=True)
    cache_function: Callable = Field(default=lambda *_: False, exclude=True)
    tool_failure_policy: ToolFailurePolicy = ToolFailurePolicy.RAISE

    async def _run(self, **kwargs: object) -> str:
        """CrewAI 在 run 中等待协程，结构化工具的 ainvoke 可直接异步执行。"""
        return await self.executor.execute(
            scope=self.scope, key=self.key, tool=self.name, arguments=kwargs,
            invoke=lambda reference: self.handler(reference, kwargs), recovery=self.recovery,
            reconcile=self.reconcile, authorize=self.authorize,
        )

    _arun = _run
