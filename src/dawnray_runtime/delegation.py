"""委派参数的取值范围由工具声明与执行端共用。"""

from collections.abc import Mapping

DELEGATION_ROLES = ("reader", "verifier")
MAX_GOAL_LENGTH = 16_000


def parse_delegation_arguments(value: Mapping[str, object]) -> tuple[str, str]:
    """委派只接受目标与角色。执行身份、访问权限和额度由父任务提供。"""
    goal, role = value.get("goal"), value.get("role")
    if (set(value) != {"goal", "role"} or not isinstance(goal, str) or not goal.strip()
            or len(goal) > MAX_GOAL_LENGTH or not isinstance(role, str) or role not in DELEGATION_ROLES):
        raise ValueError("runtime_delegation_arguments_invalid")
    return goal, role
