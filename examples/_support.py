"""为离线示例创建任务、构造模型回复并展示结果，让各示例集中说明自己的恢复场景。"""

import json
from collections.abc import Callable

from dawnray_runtime import (
    JobStatus,
    RuntimeConfiguration,
    RuntimeEngine,
    RuntimeLimits,
    RuntimeSnapshot,
)
from dawnray_runtime.local import (
    AllowAllAccess,
    LocalTools,
    MemoryJournal,
    ScriptedModel,
)
from dawnray_runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ToolCall,
)

_DEFAULT_LIMITS = RuntimeLimits()


def snapshot(goal: str, limits: RuntimeLimits = _DEFAULT_LIMITS, *, timeout: int = 600) -> RuntimeSnapshot:
    """新任务从一条用户消息开始。恢复时直接沿用原快照，避免重复添加用户请求。"""
    return RuntimeConfiguration(timeout_seconds=timeout, limits=limits).start("root", goal)


def call(reference: str, tool: str, **arguments: object) -> ToolCall:
    """同一任务内即使换了模型轮次，也要为新调用分配不同的编号。"""
    return ToolCall(call_ref=reference, tool_ref=tool, arguments_json=json.dumps(arguments))


def turn(*calls: ToolCall, answer: str = "") -> ModelTurn:
    """返回一个包含工具调用或文本回答的助手轮次。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls, content_text=answer))


async def run_demo(
    goal: str,
    produce: Callable[[ModelRequest], ModelTurn],
    tools: LocalTools,
    limits: RuntimeLimits = _DEFAULT_LIMITS,
) -> RuntimeSnapshot:
    """运行新任务，输出最终答案，并统计根任务和所有子任务合计调用了多少次模型和工具。"""
    engine = RuntimeEngine(
        snapshot(goal, limits),
        model=ScriptedModel(produce),
        journal=MemoryJournal(),
        tools=tools,
        authorization=AllowAllAccess(),
    )
    result = await engine.run()
    root = result.job(result.root_ref)
    if root.status is not JobStatus.COMPLETED or root.outcome_json is None:
        raise RuntimeError(root.reason or root.status)
    print(json.loads(root.outcome_json)["answer"])
    print(f"Model calls: {result.model_calls} | Tool calls: {result.tool_calls} | Delegations: {result.delegations}")
    return result
