"""用本地数据演示完整的执行循环。脚本决定模型如何回答，内存日志只在当前进程内保留进度。"""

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
    """把实际模型请求交给同步函数生成回复，便于离线重现多轮对话。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        """保存生成回调，每个模型请求对应一次回调。"""
        self.produce = produce

    def validate_request(self, request: ModelRequest) -> None:
        """本地脚本没有提供方的令牌限制，引擎仍会检查请求的字节数。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """将请求原样交给脚本，返回本轮完整的助手消息。"""
        return self.produce(request)


class MemoryJournal:
    """只保存当前进程的最新快照。要在进程退出后恢复，请改用持久化日志。"""

    latest: RuntimeSnapshot | None = None

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """先确认本次变更基于最新进度，再替换快照。内存日志不单独保留事件。"""
        if self.latest is not None and self.latest != expected:
            raise RuntimeExecutionInterrupted("journal_stale_writer")
        self.latest = snapshot


class AllowAllAccess:
    """为本地示例放行每一次权限检查。接入实际服务时，应用应提供与目标资源对应的授权规则。"""

    async def check(self, job: RuntimeJob) -> None:
        """所有任务均通过检查，无需查询权限服务。"""


class LocalTools:
    """注册本地工具并保存最终回答。子类实现 execute 即可处理自己的工具调用。"""

    def __init__(self, *specs: ToolSpec, validate: Callable[[], None] | None = None) -> None:
        """将应用工具和内置工具放入同一目录，只有应用工具交给 execute 处理。"""
        self.specs = specs
        self.catalog = FlatToolCatalog((*AGENT_TOOL_SPECS, *specs))
        self.bindings = tuple(ToolBinding(spec.tool_ref, self.execute, validate) for spec in specs)

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按登记顺序开放本地工具。子类可以根据任务需要只返回其中部分操作。"""
        return self.specs

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        """默认不为本轮补充额外的消息或工具结果。"""
        return ModelRequestContext()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """子类按调用内容执行已登记工具，缺少实现时报告工具标识。"""
        raise NotImplementedError(call.tool_ref)

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall, issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """只告知模型需要修正参数，省略出错字段的原值。"""
        return ToolResult("Invalid arguments", rejected=True)

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """为当前任务不可用的工具返回统一拒绝信息。"""
        return ToolResult("Tool unavailable", rejected=True)

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """工具目录本身无法完成校验时，返回与输入错误不同的提示，避免模型反复修改参数。"""
        return ToolResult("Catalog unavailable", rejected=True)

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """本地示例等完整回答生成后再返回，因此无需处理流式片段。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        """用完整的模型回答结束任务，将正文保存在 JSON 结果的 answer 字段中。"""
        answer = message.content_text
        return ToolResult(answer, outcome=JobStatus.COMPLETED, outcome_json=json.dumps({"answer": answer}))

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """用子任务目标创建第一条用户消息。角色保存在任务状态中，不混入消息正文。"""
        return (ModelMessage(role=MessageRole.USER, content_text=goal),)
