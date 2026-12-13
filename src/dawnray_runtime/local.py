"""本地运行适配器，提供脚本模型、内存日志、授权检查和工具处理器。"""

import json
from collections.abc import Callable

from dawnray_runtime.catalog import FlatToolCatalog
from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.context import ModelRequestContext
from dawnray_runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ToolCall,
)
from dawnray_runtime.state import (
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeSnapshot,
    ToolResult,
)
from dawnray_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolSpec,
)
from dawnray_runtime.tool_specs import AGENT_TOOL_SPECS


class ScriptedModel:
    """将引擎构造的模型请求交给同步回调生成完整轮次。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        """保存生成回调，每个模型请求对应一次回调。"""
        self.produce = produce

    def validate_request(self, request: ModelRequest) -> None:
        """沿用运行时的请求大小限制，跳过提供方容量预检。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """将当前请求原样传给脚本并返回模型轮次。"""
        return self.produce(request)


class MemoryJournal:
    """在当前进程的内存中保留最新快照，随进程退出释放。"""

    latest: RuntimeSnapshot | None = None

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """用本次提交替换上一份快照，事件不单独存储。"""
        if self.latest is not None and self.latest != expected:
            raise RuntimeExecutionInterrupted("journal_stale_writer")
        self.latest = snapshot


class AllowAllAccess:
    """在本地运行中批准每一次授权请求。"""

    async def check(self, job: RuntimeJob) -> None:
        """所有任务均通过检查，无需查询权限服务。"""


class LocalTools:
    """注册本地工具并接收最终文本。新增工具时实现 execute。"""

    def __init__(self, *specs: ToolSpec, validate: Callable[[], None] | None = None) -> None:
        """将业务工具与内置工具编入同一目录，业务调用统一交给 execute。"""
        self.specs = specs
        self.catalog = FlatToolCatalog((*AGENT_TOOL_SPECS, *specs))
        self.bindings = tuple(ToolBinding(spec.tool_ref, self.execute, validate) for spec in specs)

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按登记顺序开放本地工具，子类可按任务缩小操作范围。"""
        return self.specs

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        """使用默认请求上下文，任务与工具选择均沿用引擎输入。"""
        return ModelRequestContext()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """子类按调用内容执行已登记工具，缺少实现时报告工具标识。"""
        raise NotImplementedError(call.tool_ref)

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall, issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """将参数校验问题归为可供模型修正的通用拒绝结果。"""
        return ToolResult("Invalid arguments", rejected=True)

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """为当前任务不可用的工具返回统一拒绝信息。"""
        return ToolResult("Tool unavailable", rejected=True)

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """目录校验无法完成时返回拒绝结果，保留与参数错误的区别。"""
        return ToolResult("Catalog unavailable", rejected=True)

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """只交付完整回答，忽略流式片段。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        """用完整模型正文结束任务，并保存包含 answer 的 JSON 结果。"""
        answer = message.content_text
        return ToolResult(answer, outcome=JobStatus.COMPLETED, outcome_json=json.dumps({"answer": answer}))

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """将子任务目标作为首条用户消息，角色标识留在任务状态中。"""
        return (ModelMessage(role=MessageRole.USER, content_text=goal),)
