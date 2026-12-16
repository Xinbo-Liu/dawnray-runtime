"""从获权的持久检查点定位未决调用，无需启动图或构造工具运行上下文。"""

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
    """核实检查点中原计划的写入。资源和业务键由宿主按当前权限重新解析。"""
    if not isinstance(checkpoint, StateSnapshot):
        raise ValueError("checkpoint_required")
    if not callable(authorize):
        raise ValueError("inspection_authorization_required")
    check_mode(identity_mode)

    def location() -> tuple[str, str, str | None]:
        """检查点位置由线程、命名空间和存档编号共同确定。"""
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
        """作用域和业务键回调也能接触检查点，必须在回调返回后核对位置和整批计划。"""
        identity = resolve_identity(checkpoint, mode=identity_mode, thread=position[0], message=message,
                                    ref=tool_call_id, scope=scope, key=key)
        current = saved_plan(checkpoint.values)
        if location() != position or current.id != message or dumps_canonical_json(current.tool_calls) != original:
            raise ValueError("operation_identity_changed")
        return identity

    namespace, call_key = resolve()
    target = OperationTarget(scope=namespace, key=call_key, tool=call["name"], arguments=call["args"])

    async def check() -> None:
        """独立核对当前读取权限和原业务目标，不能用执行授权代替。"""
        await require_authorized(authorize(checkpoint))
        if resolve() != (namespace, call_key):
            raise ValueError("operation_identity_changed")

    return await inspect_expired(path, target=target, authorize=check, lookup=lookup,
                                 timeout_seconds=timeout_seconds, expected_attempt_ref=expected_attempt_ref)
