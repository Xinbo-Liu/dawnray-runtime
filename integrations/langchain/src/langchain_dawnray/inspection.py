"""从已保存的检查点定位结果未知的调用。查询只需要读取权限，无需启动图或构造工具执行环境。"""

from collections.abc import Awaitable, Callable
from pathlib import Path

from langgraph.types import StateSnapshot

from dawnray_runtime.execution_ports import require_authorized
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import Lookup, Observation, inspect_expired
from dawnray_runtime.strict_json import dumps_canonical_json
from langchain_dawnray._identity import DEFAULT_SCOPE, IdentityMode, check_mode, resolve_identity, saved_plan


async def inspect_expired_tool(
    path: str | Path, *, checkpoint: StateSnapshot, tool_call_id: str,
    authorize: Callable[[StateSnapshot], Awaitable[None]], lookup: Lookup, timeout_seconds: float,
    identity_mode: IdentityMode = "thread",
    scope: str | Callable[[StateSnapshot], str] = DEFAULT_SCOPE,
    key: Callable[[StateSnapshot], str] | None = None,
    expected_attempt_ref: str | None = None,
) -> Observation:
    """核实原计划中的写入。应用根据检查点重新确定目标资源和业务键，并检查当前调用方的读取权限。"""
    if not isinstance(checkpoint, StateSnapshot):
        raise ValueError("checkpoint_required")
    if not callable(authorize):
        raise ValueError("inspection_authorization_required")
    check_mode(identity_mode)

    def location() -> tuple[str, str, str | None]:
        """用线程、命名空间和检查点编号定位原计划，避免混用不同次保存的状态。"""
        config = checkpoint.config.get("configurable", {})
        thread, saved = config.get("thread_id"), config.get("checkpoint_id")
        if not all(isinstance(v, str) and v.strip() for v in (thread, saved)):
            raise ValueError("checkpoint_required")
        return thread, saved, config.get("checkpoint_ns")

    position = location()
    plan = saved_plan(checkpoint.values)
    call = next((item for item in plan.tool_calls if item["id"] == tool_call_id), None)
    if call is None:
        raise ValueError("planned_tool_required")
    message = plan.id
    original = dumps_canonical_json(plan.tool_calls)

    def resolve() -> tuple[str, str]:
        """计算作用域和业务键的回调也能访问检查点。回调返回后，须确认检查点位置和整批计划都未改变。"""
        identity = resolve_identity(checkpoint, mode=identity_mode, thread=position[0], message=message,
                                    ref=tool_call_id, scope=scope, key=key)
        current = saved_plan(checkpoint.values)
        if location() != position or current.id != message or dumps_canonical_json(current.tool_calls) != original:
            raise ValueError("operation_identity_changed")
        return identity

    namespace, call_key = resolve()
    target = OperationTarget(scope=namespace, key=call_key, tool=call["name"], arguments=call["args"])

    async def check() -> None:
        """重新检查读取权限和原业务目标。曾经获准执行工具，不能证明现在仍有权查看结果。"""
        await require_authorized(authorize(checkpoint))
        if resolve() != (namespace, call_key):
            raise ValueError("operation_identity_changed")

    return await inspect_expired(path, target=target, authorize=check, lookup=lookup,
                                 timeout_seconds=timeout_seconds, expected_attempt_ref=expected_attempt_ref)
