"""执行引擎通过这些接口保存进度、调用业务工具、核对权限和交付回答。"""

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
    """在同一事务内核对写入租约和版本并提交快照与事件。失去执行权时以 RuntimeExecutionInterrupted 的子类中止根任务。"""

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """提交成功后返回。提交结果未知时引擎停止本轮执行，恢复以日志中最新的已提交快照为准。"""


class RuntimeToolsPort(Protocol):
    """按任务提供可用操作、调用处理器和结果校验，重试策略随操作定义登记。"""

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按稳定顺序返回当前任务获准的已登记工具或其操作子集。引擎另行提供编排工具。"""

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        """用本次已选规格构造请求上下文，工具列表为空时仍可提供当次事实。"""

    @property
    def catalog(self) -> ToolCatalogPort:
        """返回执行使用的已编译完整目录。工具定义须与全部处理器绑定对应。"""

    @property
    def bindings(self) -> tuple[ToolBinding[RuntimeJob, ToolCall, ToolResult], ...]:
        """绑定本任务的业务及任务控制处理器，不含核心编排处理器。"""

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall,
                          issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """将校验问题转换为模型可用的参数反馈，省略受保护的参数值。"""

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """将未获准的调用标记为拒绝，反馈中省略隐藏的参数定义。"""

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """目录校验失败时返回工具不可用的结果，与参数错误分开处理。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        """校验正文并返回终态或修订反馈。若只保存了回答，恢复时会对同一正文再次校验。"""

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """按生成顺序接收正文分片，可在授权和校验完成后发布缓冲内容。"""

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """为独立子目标建立明确上下文，不复制父任务隐藏状态。"""


class RuntimeAuthorizationPort(Protocol):
    """每次模型读取、工具执行和结果交付均重新授权。"""

    async def check(self, job: RuntimeJob) -> None:
        """拒绝、核验依赖不可用或截止耗尽时抛出 RuntimeExecutionInterrupted 派生异常。"""
