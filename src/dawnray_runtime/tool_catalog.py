"""工具与操作的不可变定义。模型、授权、执行绑定及管理输出共用同一身份。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol, cast

from dawnray_runtime.native_model import ToolDefinition, read_json_object
from dawnray_runtime.strict_json import JsonValue, dumps_canonical_json

type ToolRecovery = Literal["safe_retry", "block_unknown"]


class ToolCatalogError(ValueError):
    """目录、绑定与 Schema 执行的可定位错误，不携带调用参数或资源凭据。"""

    def __init__(self, reference: str, code: str, message: str) -> None:
        """维护输出使用稳定引用和错误码，启动异常保留可读原因。"""
        super().__init__(message)
        self.reference, self.code = reference, code


@dataclass(frozen=True, slots=True)
class ToolOperation:
    """recovery 定义重试策略，delegatable 控制子任务可见性。权限范围、资源和风险字段提供操作描述。"""

    operation_id: str
    effect: str | None = None
    recovery: ToolRecovery = "block_unknown"
    delegatable: bool = True
    required_scopes: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    risk: str | None = None

    def __post_init__(self) -> None:
        """校验操作标识、调度策略与描述字段的格式。"""
        if (not isinstance(self.operation_id, str) or not self.operation_id
                or self.operation_id.strip() != self.operation_id):
            raise ValueError("工具操作缺少稳定身份")
        if self.recovery not in ("safe_retry", "block_unknown") or type(self.delegatable) is not bool:
            raise ValueError("工具恢复或委派策略非法")
        for label in (self.effect, self.risk):
            if label is not None and (not isinstance(label, str) or not label.strip()):
                raise ValueError("工具操作标签必须为非空文本")
        for values in (self.required_scopes, self.resources):
            if type(values) is not tuple or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("工具操作策略必须使用不可变文本集合")
            if len(set(values)) != len(values):
                raise ValueError("工具操作策略引用重复")

    @property
    def retry_safe(self) -> bool:
        """声明该操作是否允许自动重试。恢复时还须核对原计划和当前可用范围。"""
        return self.recovery == "safe_retry"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpec:
    """领域持有的唯一工具定义。JSON 文本防止共享嵌套字典被调用方改写。"""

    tool_ref: str
    description: str
    owner: str | None = None
    category: str | None = None
    parameters_json: str
    operations: tuple[ToolOperation, ...]
    selector: str | None = None
    lifecycle: Literal["draft", "active", "deprecated", "retired"] = "active"

    def __post_init__(self) -> None:
        """核对稳定身份、策略闭包与参数对象。具体参数约束由工具目录校验。"""
        for text in (self.tool_ref, self.description):
            if not isinstance(text, str) or not text.strip() or text != text.strip():
                raise ValueError("工具身份及说明必须明确")
        for label in (self.owner, self.category):
            if label is not None and (not isinstance(label, str) or not label.strip()):
                raise ValueError("工具标签必须为非空文本")
        if self.lifecycle not in ("draft", "active", "deprecated", "retired"):
            raise ValueError("工具生命周期非法")
        if type(self.operations) is not tuple or not self.operations or any(
            type(operation) is not ToolOperation for operation in self.operations
        ):
            raise ValueError("工具必须声明不可变操作集合")
        if len({operation.operation_id for operation in self.operations}) != len(self.operations):
            raise ToolCatalogError(self.tool_ref, "duplicate_operation", "工具操作身份重复")
        parameters = read_json_object(self.parameters_json)
        if parameters.get("type") != "object":
            raise ValueError("工具参数根必须为对象")
        if self.selector is None and len(self.operations) != 1:
            raise ValueError("多操作工具必须声明选择字段")
        if self.selector is not None and (not self.selector or not isinstance(self.selector, str)):
            raise ValueError("操作选择字段非法")
        if self.selector is not None:
            properties = parameters.get("properties")
            required = parameters.get("required")
            selected = properties.get(self.selector) if isinstance(properties, dict) else None
            expected = [operation.operation_id for operation in self.operations]
            if (not isinstance(selected, dict) or selected.get("type") != "string"
                    or selected.get("enum") != expected or not isinstance(required, list)
                    or self.selector not in required):
                raise ToolCatalogError(self.tool_ref, "selector_mismatch",
                                       "选择字段须为必填字符串，枚举值须与操作集合一致：" + self.tool_ref)
        object.__setattr__(self, "parameters_json", dumps_canonical_json(parameters))

    @property
    def parameters(self) -> dict[str, object]:
        """返回独立参数视图，修改视图不会修改已登记的定义。"""
        return read_json_object(self.parameters_json)

    @property
    def lifecycle_allows_calls(self) -> bool:
        """仅表示定义生命周期允许派发，授权、资源和操作范围仍须分别核对。"""
        return self.lifecycle in {"active", "deprecated"}

    def for_operations(self, *operation_ids: str) -> ToolSpec:
        """按登记顺序选取操作，同时收窄模型可见的枚举值。"""
        operations = tuple(op for op in self.operations if op.operation_id in operation_ids)
        if not operations or len(operations) != len(operation_ids):
            raise ValueError("须选择一个或多个互不重复的已登记操作")
        if self.selector is None or operations == self.operations:
            return self
        parameters = self.parameters
        properties = cast(dict[str, dict[str, object]], parameters["properties"])
        properties[self.selector]["enum"] = [op.operation_id for op in operations]
        return replace(self, operations=operations, parameters_json=dumps_canonical_json(parameters))

    def accepts(self, offered: ToolSpec) -> bool:
        """核对工具身份、生命周期、参数和操作策略，允许选取已登记操作的子集。"""
        if (not self.lifecycle_allows_calls or not offered.lifecycle_allows_calls
                or self.tool_ref != offered.tool_ref or self.selector != offered.selector):
            return False
        if self is offered:
            return True
        if any(op not in self.operations for op in offered.operations):
            return False
        subset = self.for_operations(*(op.operation_id for op in offered.operations))
        return subset.parameters_json == offered.parameters_json

    def select(self, offered: ToolSpec, *, child: bool) -> ToolSpec | None:
        """先比对已登记的操作和参数约束，再从子任务范围中移除不可委派的操作。"""
        if not self.accepts(offered):
            return None
        if not child:
            return offered
        allowed = [op.operation_id for op in offered.operations if op.delegatable]
        return offered.for_operations(*allowed) if allowed else None

    def selected_operation(self, arguments: Mapping[str, object]) -> ToolOperation | None:
        """精确选择当前调用操作，未知选择不能借用其他操作的策略。"""
        selected = arguments.get(self.selector) if self.selector is not None else self.operations[0].operation_id
        return next((operation for operation in self.operations if operation.operation_id == selected), None)

    def retry_safe(self, arguments_json: str, *, operation_id: str | None = None) -> bool:
        """恢复时须匹配原计划的操作，其他操作不能借出重试许可。"""
        operation = self.selected_operation(read_json_object(arguments_json))
        return (self.lifecycle_allows_calls and operation is not None and operation.retry_safe
                and (operation_id is None or operation.operation_id == operation_id))

    def model_definition(self) -> ToolDefinition:
        """模型协议只投影名称、说明和参数，管理策略不作为模型输入。"""
        return ToolDefinition(
            tool_ref=self.tool_ref, description=self.description, parameters_json=self.parameters_json,
        )


def define_tool(
    *, tool_ref: str, description: str, owner: str | None = None, category: str | None = None,
    parameters: object, operations: tuple[ToolOperation, ...] = (ToolOperation("execute"),),
    selector: str | None = None,
) -> ToolSpec:
    """把领域 Schema 序列化一次，单操作工具不额外增加模型参数。"""
    return ToolSpec(tool_ref=tool_ref, description=description, owner=owner, category=category,
        parameters_json=dumps_canonical_json(parameters), operations=operations, selector=selector)


@dataclass(frozen=True, slots=True)
class ToolArgumentIssue:
    """一次可修正的字段诊断，只含合同事实与 JSON 类型。"""

    path: tuple[str | int, ...]
    rule: str
    actual_type: str
    expected_types: tuple[str, ...]
    bounds: tuple[tuple[str, int | float], ...]

    def document(self) -> dict[str, JsonValue]:
        """输出字段诊断，不包含用户输入的原值。"""
        return {"path": list(self.path), "rule": self.rule, "actual_type": self.actual_type,
                "expected_types": list(self.expected_types), "bounds": dict(self.bounds)}


class ToolCatalogPort(Protocol):
    """执行核心消费已编译目录，不依赖 Schema 库或具体业务模块。"""

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """按确定顺序返回不可变定义。"""

    def get(self, tool_ref: str) -> ToolSpec:
        """读取实际登记的定义，未知引用失败。"""

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """按冻结策略核参数。返回有界字段诊断，合同执行失败抛 ToolCatalogError。"""


@dataclass(frozen=True, slots=True)
class ToolBinding[Context, Call, Result]:
    """绑定处理器及可选的当前输入校验。两者都属于本次执行上下文，不进入快照。"""

    tool_ref: str
    execute: Callable[[Context, Call], Awaitable[Result]]
    validate: Callable[[], None] | None = None


def validate_tool_bindings(declared_references: Iterable[str], references: Iterable[str]) -> None:
    """运行装配和维护验证共用绑定闭包检查，不允许缺失、多余或重复处理器。"""
    bound: set[str] = set()
    for reference in references:
        if reference in bound:
            raise ToolCatalogError(reference, "duplicate_binding", "工具执行绑定重复")
        bound.add(reference)
    declared: set[str] = set()
    for reference in declared_references:
        if reference in declared:
            raise ToolCatalogError(reference, "duplicate_tool", "工具身份重复")
        declared.add(reference)
    if missing := declared - bound:
        raise ToolCatalogError(min(missing), "missing_binding", "工具定义缺少执行绑定")
    if unexpected := bound - declared:
        raise ToolCatalogError(min(unexpected), "unexpected_binding", "执行绑定没有对应工具定义")
