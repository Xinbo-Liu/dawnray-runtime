"""通过 ToolCatalogPort 实现扁平对象的工具参数登记与校验。"""

from collections.abc import Iterable
from typing import NamedTuple, TypeGuard

from dawnray_runtime.native_model import read_json_object
from dawnray_runtime.tool_catalog import ToolArgumentIssue, ToolCatalogError, ToolSpec

_TYPES = {str: "string", int: "integer", bool: "boolean", float: "number",
          type(None): "null", list: "array", dict: "object"}
_BOUNDS = {"string": ("minLength", "maxLength"), "integer": ("minimum", "maximum"),
           "number": ("minimum", "maximum"), "boolean": ()}


class _Field(NamedTuple):
    """保留登记时核实的标量约束，派发时不再解释原始 Schema。"""

    kind: str
    choices: tuple[object, ...]
    bounds: tuple[tuple[str, int | float], ...]


class _Schema(NamedTuple):
    """预先核验必填项与字段的对应关系。"""

    fields: dict[str, _Field]
    required: tuple[str, ...]
    allow_extra: bool


def _matches(value: object, kind: str) -> TypeGuard[str | int | float]:
    """只匹配标量。JSON 布尔值不参与整数或数值匹配。"""
    return kind in _BOUNDS and (_TYPES[type(value)] == kind or (kind == "number" and type(value) is int))


def _check_schema(spec: ToolSpec) -> _Schema:
    """不支持的约束在登记时失败，避免派发时静默忽略。"""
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
    """只接受显式登记的工具，验证对象字段的类型、枚举和上下界。"""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        self._tools: dict[str, tuple[ToolSpec, _Schema]] = {}
        for spec in specs:
            if spec.tool_ref in self._tools:
                raise ToolCatalogError(spec.tool_ref, "duplicate_tool", "工具身份重复")
            self._tools[spec.tool_ref] = spec, _check_schema(spec)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(spec for spec, _ in self._tools.values())

    def _lookup(self, tool_ref: str) -> tuple[ToolSpec, _Schema]:
        try:
            return self._tools[tool_ref]
        except KeyError:
            raise ToolCatalogError(tool_ref, "unknown_tool", "工具未登记") from None

    def get(self, tool_ref: str) -> ToolSpec:
        return self._lookup(tool_ref)[0]

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """返回首个可修正的参数错误，避免将参数原值传入诊断。"""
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
