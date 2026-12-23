"""工具定义把模型可选的操作和实际执行的处理器关联起来。任务可以缩小可用范围，但不能改写已登记的规则。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol, cast

from dawnray_runtime.native_model import ToolDefinition, read_json_object
from dawnray_runtime.strict_json import JsonValue, dumps_canonical_json

type ToolRecovery = Literal["safe_retry", "block_unknown"]


class ToolCatalogError(ValueError):
    """指明哪个工具在检查目录、处理器或参数约束时出错。错误中不包含调用参数或资源凭据。"""

    def __init__(self, reference: str, code: str, message: str) -> None:
        """用稳定的工具标识和错误码方便程序定位问题，同时保留便于阅读的启动错误说明。"""
        super().__init__(message)
        self.reference, self.code = reference, code


@dataclass(frozen=True, slots=True)
class ToolOperation:
    """为每项操作指定恢复和委派策略，让同一个工具能分别处理读取和写入。

    recovery 默认为 block_unknown，结果未知时先暂停。只有允许安全重复的操作才应选用 safe_retry。
    delegatable 默认为 True，设为 False 后只有根任务可以使用该操作。权限范围、资源和风险字段
    描述操作可能影响什么，实际访问权限由应用检查。
    """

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
        """当前定义是否允许自动重试。恢复时还要核对原计划和任务现在能使用的操作。"""
        return self.recovery == "safe_retry"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpec:
    """用 JSON 文本保存工具的参数定义，避免调用方通过共享的嵌套字典修改已登记的约束。"""

    tool_ref: str
    description: str
    owner: str | None = None
    category: str | None = None
    parameters_json: str
    operations: tuple[ToolOperation, ...]
    selector: str | None = None
    lifecycle: Literal["draft", "active", "deprecated", "retired"] = "active"

    def __post_init__(self) -> None:
        """检查工具标识、参数对象和操作选择字段是否一致。具体字段的取值约束由工具目录检查。"""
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
        """每次返回一份独立的参数定义，调用方修改它不会影响已登记的工具。"""
        return read_json_object(self.parameters_json)

    @property
    def lifecycle_allows_calls(self) -> bool:
        """判断工具当前是否允许执行。能否访问资源或使用某项操作，还须单独检查。"""
        return self.lifecycle in {"active", "deprecated"}

    def for_operations(self, *operation_ids: str) -> ToolSpec:
        """按登记顺序选出可用操作，同时收窄模型看到的枚举，避免模型继续选择已移除的操作。"""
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
        """允许从已登记的操作中选取一部分，但工具标识、生命周期、参数约束和所选操作的策略必须保持一致。"""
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
        """先确认定义与登记内容一致，再为子任务排除不能委派的操作。"""
        if not self.accepts(offered):
            return None
        if not child:
            return offered
        allowed = [op.operation_id for op in offered.operations if op.delegatable]
        return offered.for_operations(*allowed) if allowed else None

    def selected_operation(self, arguments: Mapping[str, object]) -> ToolOperation | None:
        """根据本次参数确定要执行的操作。无法识别选择值时不能套用其他操作的策略。"""
        selected = arguments.get(self.selector) if self.selector is not None else self.operations[0].operation_id
        return next((operation for operation in self.operations if operation.operation_id == selected), None)

    def retry_safe(self, arguments_json: str, *, operation_id: str | None = None) -> bool:
        """只有匹配原计划的操作才能重试，避免同一工具中可重复的读取意外放宽写入限制。"""
        operation = self.selected_operation(read_json_object(arguments_json))
        return (self.lifecycle_allows_calls and operation is not None and operation.retry_safe
                and (operation_id is None or operation.operation_id == operation_id))

    def model_definition(self) -> ToolDefinition:
        """只向模型提供工具名、说明和参数。执行策略留给应用和引擎处理。"""
        return ToolDefinition(
            tool_ref=self.tool_ref, description=self.description, parameters_json=self.parameters_json,
        )


def define_tool(
    *, tool_ref: str, description: str, owner: str | None = None, category: str | None = None,
    parameters: object, operations: tuple[ToolOperation, ...] = (ToolOperation("execute"),),
    selector: str | None = None,
) -> ToolSpec:
    """将应用提供的 Schema 编码一次。工具只有一种操作时，无需让模型多传一个选择字段。"""
    return ToolSpec(tool_ref=tool_ref, description=description, owner=owner, category=category,
        parameters_json=dumps_canonical_json(parameters), operations=operations, selector=selector)


@dataclass(frozen=True, slots=True)
class ToolArgumentIssue:
    """描述一个可以由模型修正的字段错误，只包含约束和实际的 JSON 类型。"""

    path: tuple[str | int, ...]
    rule: str
    actual_type: str
    expected_types: tuple[str, ...]
    bounds: tuple[tuple[str, int | float], ...]

    def document(self) -> dict[str, JsonValue]:
        """告知调用方哪个字段不合要求，省略用户传入的原值。"""
        return {"path": list(self.path), "rule": self.rule, "actual_type": self.actual_type,
                "expected_types": list(self.expected_types), "bounds": dict(self.bounds)}


class ToolCatalogPort(Protocol):
    """引擎通过此接口查询和校验工具，因此应用可以自行选择 Schema 库或实现更复杂的参数规则。"""

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """按固定顺序返回不可变的工具定义，保证重建请求时模型看到的排列一致。"""

    def get(self, tool_ref: str) -> ToolSpec:
        """返回已登记的工具定义。标识不存在时直接报错，避免匹配到其他工具。"""

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """按登记时的规则检查参数。可修正的输入错误只返回有限的字段说明，规则本身无法执行时抛出 ToolCatalogError。"""


@dataclass(frozen=True, slots=True)
class ToolBinding[Context, Call, Result]:
    """将工具绑定到处理器和可选的输入校验器。恢复时由应用重新提供这些函数，快照只保存数据。"""

    tool_ref: str
    execute: Callable[[Context, Call], Awaitable[Result]]
    validate: Callable[[], None] | None = None


def validate_tool_bindings(declared_references: Iterable[str], references: Iterable[str]) -> None:
    """启动和维护时都要确认每个工具恰好有一个处理器，且没有处理器指向未登记的工具。"""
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
