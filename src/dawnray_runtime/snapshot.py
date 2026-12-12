"""将受信任的本地任务快照编码为 JSON，恢复时重新核对每层对象的类型与约束。"""

from dataclasses import asdict, fields, is_dataclass
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from dawnray_runtime.state import RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json


def dumps_snapshot(snapshot: RuntimeSnapshot) -> str:
    """保留调用身份、已用额度和私有续接内容。调用方负责存储访问控制。"""
    if not isinstance(snapshot, RuntimeSnapshot):
        raise TypeError("snapshot_expected")
    return dumps_canonical_json(asdict(snapshot))


@cache
def _schema(cls: type) -> dict[str, type]:
    """仅读取本包数据类的字段定义，不从快照导入类或执行表达式。"""
    hints = get_type_hints(cls)
    return {field.name: hints[field.name] for field in fields(cls)}


def _decode(expected: type, value: object) -> object:
    """快照类型只含数据类、枚举、同类型元素组成的元组、可空字段和标量。"""
    origin = get_origin(expected)
    if origin is UnionType:
        concrete, optional = get_args(expected)
        if optional is not type(None):
            raise TypeError("unsupported_snapshot_union")
        return None if value is None else _decode(concrete, value)
    if origin is tuple:
        if not isinstance(value, list):
            raise ValueError("snapshot_array_expected")
        item_type, _ = get_args(expected)
        return tuple(_decode(item_type, item) for item in value)
    if is_dataclass(expected):
        schema = _schema(expected)
        if not isinstance(value, dict) or value.keys() != schema.keys():
            raise ValueError(f"snapshot_fields_invalid:{expected.__name__}")
        return expected(**{key: _decode(kind, value[key]) for key, kind in schema.items()})
    if issubclass(expected, StrEnum) and isinstance(value, str):
        return expected(value)
    if type(value) is expected or (expected is float and type(value) is int):
        return value
    raise ValueError("snapshot_type_invalid")


def loads_snapshot(text: str) -> RuntimeSnapshot:
    """恢复同版本的完整快照。字段缺失时拒绝恢复，避免默认值重置计数或执行状态。"""
    try:
        result = _decode(RuntimeSnapshot, loads_strict_json(text))
        if not isinstance(result, RuntimeSnapshot):
            raise TypeError("snapshot_expected")
    except (TypeError, OverflowError) as error:
        raise ValueError("snapshot_invalid") from error
    return result
