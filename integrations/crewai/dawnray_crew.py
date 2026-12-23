"""让 CrewAI 的同步和异步入口使用相同的业务键，切换调用方式后仍可找回原结果。"""

from collections.abc import Awaitable, Callable

from crewai.tools import BaseTool, ToolFailurePolicy
from pydantic import Field

from dawnray_runtime.execution import Authorize, Reconcile, ToolExecutor, ToolRecovery


class RecoveryTool(BaseTool):
    """应用绑定执行器、业务键和回调，模型只能填写 args_schema 声明的参数。"""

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
        """同步入口 run 会等待协程完成，结构化工具的 ainvoke 可以直接异步调用。"""
        return await self.executor.execute(
            scope=self.scope, key=self.key, tool=self.name, arguments=kwargs,
            invoke=lambda reference: self.handler(reference, kwargs), recovery=self.recovery,
            reconcile=self.reconcile, authorize=self.authorize,
        )

    _arun = _run
