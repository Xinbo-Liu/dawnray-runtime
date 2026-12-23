"""引擎通过这些接口取得应用的工具和权限，在推进任务之前确认进度已经保存。"""

from collections.abc import Awaitable
from typing import Protocol

from dawnray_runtime.context import ModelRequestContext
from dawnray_runtime.native_model import ModelMessage, ToolCall
from dawnray_runtime.state import RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from dawnray_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolCatalogPort,
    ToolSpec,
)


class RuntimeJournalPort(Protocol):
    """在同一事务内核对写入权和版本。失去执行权时抛出 RuntimeExecutionInterrupted 或其子类，中断整棵任务树。"""

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """在同一事务中提交原始事件与快照。首次写入不得覆盖已有任务，续写时须核对 expected 和版本。

        只有确认提交后才能正常返回，无法确认时应抛出异常。收到 asyncio.CancelledError 时，
        即使事务已经提交，也应在有限时间内完成清理并重新抛出原异常，以便调用方停止后续操作。
        """


class RuntimeToolsPort(Protocol):
    """应用决定任务能使用哪些操作、如何执行以及怎样检查回答。恢复策略随操作一起登记。"""

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按固定顺序返回当前任务获准使用的工具或部分操作。引擎另外提供管理子任务的工具。"""

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        """按本轮实际选中的工具补充请求上下文。即使没有选中工具，应用仍可提供本轮需要的事实。"""

    @property
    def catalog(self) -> ToolCatalogPort:
        """返回编译后的完整工具目录。引擎用它检查本次选中的定义与处理器是否匹配。"""

    @property
    def bindings(self) -> tuple[ToolBinding[RuntimeJob, ToolCall, ToolResult], ...]:
        """为任务绑定业务工具和任务控制工具的处理器。引擎内置的处理器无需重复绑定。"""

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall,
                          issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """用 rejected=True 告知模型参数有误，反馈中省略受保护的参数值。"""

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """返回标有 rejected=True 的拒绝回执，不向模型透露隐藏的参数定义。"""

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """目录校验失败时用 rejected=True 表明工具不可用，避免让模型误以为修改参数即可重试。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        """校验回答并决定结束任务还是要求修订。若中断时只保存了回答，恢复后可能再次校验同一正文。"""

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """按生成顺序接收正文片段。应用可以先缓存，等权限和内容都通过检查后再发布。"""

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """为子任务明确指定完成目标所需的上下文，避免复制父任务中未公开的状态。"""


class RuntimeAuthorizationPort(Protocol):
    """检查任务能否继续执行或核实结果。应用还需单独控制对已保存数据的访问。"""

    async def check(self, job: RuntimeJob) -> None:
        """通过时返回 None，拒绝时抛出异常。需中断整棵任务树时抛出 RuntimeExecutionInterrupted。"""


async def require_authorized(check: Awaitable[object]) -> None:
    """仅将 None 视为允许。其他返回值触发 PermissionError，回调抛出的异常原样传给调用方。"""
    if await check is not None:
        raise PermissionError("authorization_must_return_none")
