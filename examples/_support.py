"""离线示例共用的任务、工具调用和结果展示。"""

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
    """新任务从一条用户消息开始，恢复时直接使用原快照。"""
    return RuntimeConfiguration(timeout_seconds=timeout, limits=limits).start("root", goal)


def call(reference: str, tool: str, **arguments: object) -> ToolCall:
    """同一个任务内，工具调用编号跨轮次保持唯一。"""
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
    """运行一个新任务，输出最终答案和全任务树的实际调用量。"""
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
