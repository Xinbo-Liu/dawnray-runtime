"""声明委派工具和执行委派时使用同一组参数限制，避免模型看到的取值范围与实际允许的范围不一致。"""

from collections.abc import Mapping

DELEGATION_ROLES = ("reader", "verifier")
MAX_GOAL_LENGTH = 16_000


def parse_delegation_arguments(value: Mapping[str, object]) -> tuple[str, str]:
    """委派请求只能指定目标和角色。子任务的执行标识、权限和可用次数由父任务决定。"""
    goal, role = value.get("goal"), value.get("role")
    if (set(value) != {"goal", "role"} or not isinstance(goal, str) or not goal.strip()
            or len(goal) > MAX_GOAL_LENGTH or not isinstance(role, str) or role not in DELEGATION_ROLES):
        raise ValueError("runtime_delegation_arguments_invalid")
    return goal, role
