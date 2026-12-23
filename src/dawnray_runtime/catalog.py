"""在登记时把扁平对象的参数约束整理成可直接检查的规则，避免每次工具调用都重新解析 Schema。"""

from collections.abc import Iterable
from typing import NamedTuple, TypeGuard

from dawnray_runtime.native_model import read_json_object
from dawnray_runtime.tool_catalog import ToolArgumentIssue, ToolCatalogError, ToolSpec

_TYPES = {str: "string", int: "integer", bool: "boolean", float: "number",
          type(None): "null", list: "array", dict: "object"}
_BOUNDS = {"string": ("minLength", "maxLength"), "integer": ("minimum", "maximum"),
           "number": ("minimum", "maximum"), "boolean": ()}


class _Field(NamedTuple):
    """保存登记时已检查的标量约束，执行时可直接用来核对参数。"""

    kind: str
    choices: tuple[object, ...]
    bounds: tuple[tuple[str, int | float], ...]


class _Schema(NamedTuple):
    """确认每个必填项都有对应的字段定义。"""

    fields: dict[str, _Field]
    required: tuple[str, ...]
    allow_extra: bool


def _matches(value: object, kind: str) -> TypeGuard[str | int | float]:
    """只匹配 JSON 标量。即使 Python 把布尔值视为整数，这里也不允许用布尔值替代数值。"""
    return kind in _BOUNDS and (_TYPES[type(value)] == kind or (kind == "number" and type(value) is int))


def _check_schema(spec: ToolSpec) -> _Schema:
    """登记时就拒绝不支持的约束，避免实际执行时忽略应用声明的规则。"""
    schema = spec.parameters
    props = schema.get("properties", {})
    required = schema.get("required", [])
    allow_extra = schema.get("additionalProperties", True)
    invalid = ToolCatalogError(spec.tool_ref, "unsupported_schema", "仅支持扁平对象及标量参数")
    if (schema.keys() - {"type", "properties", "required", "additionalProperties", "description"}
            or type(allow_extra) is not bool
            or not isinstance(props, dict) or not isinstance(required, list)
            or any(type(key) is not str or key not in props for key in required)
            or len(set(required)) != len(required)):
        raise invalid
    fields = {}
    for name, rule in props.items():
        if not isinstance(rule, dict) or not isinstance(kind := rule.get("type"), str) or kind not in _BOUNDS:
            raise invalid
        if rule.keys() - {"type", "description", "enum", *_BOUNDS[kind]}:
            raise invalid
        choices = rule.get("enum", [])
        if (not isinstance(choices, list) or ("enum" in rule and not choices)
                or any(not _matches(v, kind) for v in choices)):
            raise invalid
        bounds = []
        for key in _BOUNDS[kind]:
            if key in rule:
                value = rule[key]
                if type(value) not in (float, int) or (kind == "string" and (type(value) is not int or value < 0)):
                    raise invalid
                bounds.append((key, value))
        fields[name] = _Field(kind, tuple(choices), tuple(bounds))
    return _Schema(fields, tuple(required), allow_extra)


class FlatToolCatalog:
    """只校验已登记工具的参数，逐项检查字段类型、枚举值和上下界。"""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        """按登记顺序建索引，工具重名或约束无法执行时立即拒绝整份目录。"""
        self._tools: dict[str, tuple[ToolSpec, _Schema]] = {}
        for spec in specs:
            if spec.tool_ref in self._tools:
                raise ToolCatalogError(spec.tool_ref, "duplicate_tool", "工具身份重复")
            self._tools[spec.tool_ref] = spec, _check_schema(spec)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """按登记顺序返回完整定义。哪些操作可供当前任务使用，由应用另外选择。"""
        return tuple(spec for spec, _ in self._tools.values())

    def _lookup(self, tool_ref: str) -> tuple[ToolSpec, _Schema]:
        """区分工具没有登记和参数填错。只有后者能由模型修正。"""
        try:
            return self._tools[tool_ref]
        except KeyError:
            raise ToolCatalogError(tool_ref, "unknown_tool", "工具未登记") from None

    def get(self, tool_ref: str) -> ToolSpec:
        """返回原登记规格，未知标识抛出 ToolCatalogError。"""
        return self._lookup(tool_ref)[0]

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """只报告第一个可修正的字段错误，避免在错误说明中带出参数原值。"""
        _, schema = self._lookup(tool_ref)
        args = read_json_object(arguments_json)
        for key in schema.required:
            if key not in args:
                return (ToolArgumentIssue((key,), "required", "missing", (schema.fields[key].kind,), ()),)
        for key, value in args.items():
            actual = _TYPES[type(value)]
            rule = schema.fields.get(key)
            if rule is None:
                if schema.allow_extra:
                    continue
                return (ToolArgumentIssue((), "additionalProperties", actual, (), ()),)
            kind = rule.kind
            if not _matches(value, kind):
                return (ToolArgumentIssue((key,), "type", actual, (kind,), ()),)
            if rule.choices and value not in rule.choices:
                return (ToolArgumentIssue((key,), "enum", actual, (kind,), (("enumSize", len(rule.choices)),)),)
            measured = len(value) if isinstance(value, str) else value
            for bound, limit in rule.bounds:
                outside = measured < limit if bound.startswith("min") else measured > limit
                if outside:
                    return (ToolArgumentIssue((key,), bound, actual, (kind,), ((bound, limit),)),)
        return ()
