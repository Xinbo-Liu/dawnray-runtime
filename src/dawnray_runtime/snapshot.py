"""将任务树保存为本地 JSON 快照。恢复时逐层核对类型和状态约束，避免把残缺的记录当成有效进度。"""

from dataclasses import fields, is_dataclass
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from dawnray_runtime.state import RuntimeSnapshot
from dawnray_runtime.strict_json import canonical_json_encoder, loads_strict_json

_FORMAT_VERSION = 1


class UnsupportedSnapshotVersion(ValueError):
    """缺少格式版本或当前实现不支持该版本。请保留原记录并停止恢复。"""


def _snapshot_fields(value: object) -> dict[str, object]:
    """编码器访问某个数据类时才展开它的字段，避免在编码前复制整棵任务树。"""
    if not is_dataclass(value) or isinstance(value, type):
        raise TypeError("snapshot_type_invalid")
    return {field.name: getattr(value, field.name) for field in fields(value)}


_encode_snapshot = canonical_json_encoder(default=_snapshot_fields)


def dumps_snapshot(snapshot: RuntimeSnapshot) -> str:
    """保留调用标识、已用次数和模型接续对话所需的私有内容。调用方负责限制快照的读取权限。"""
    if not isinstance(snapshot, RuntimeSnapshot):
        raise TypeError("snapshot_expected")
    return _encode_snapshot({"format_version": _FORMAT_VERSION, "snapshot": snapshot})


@cache
def _schema(cls: type) -> dict[str, type]:
    """只从本包的数据类读取字段定义，避免按快照内容导入类或执行表达式。"""
    hints = get_type_hints(cls)
    return {field.name: hints[field.name] for field in fields(cls)}


def _decode(expected: type, value: object) -> object:
    """按声明的类型恢复字段。只接受数据类、枚举、元素类型一致的元组、可空字段和标量。"""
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
        fields_in = {key: _decode(kind, value[key]) for key, kind in schema.items()}
        decoded = expected(**fields_in)
        # 新任务可以推算初始消息数和必须保留的索引。恢复时沿用这些默认值会掩盖记录损坏。
        if any(getattr(decoded, name) != saved for name, saved in fields_in.items()):
            raise ValueError(f"snapshot_fields_invalid:{expected.__name__}")
        return decoded
    if issubclass(expected, StrEnum) and isinstance(value, str):
        return expected(value)
    if expected is str and isinstance(value, str):
        # JSON 转义可以表示孤立的代理码点。恢复时就检查 UTF-8 编码，避免下一次保存才发现错误。
        value.encode("utf-8")
        return value
    if type(value) is expected or (expected is float and type(value) is int):
        return value
    raise ValueError("snapshot_type_invalid")


def loads_snapshot(text: str) -> RuntimeSnapshot:
    """按格式版本还原完整快照。缺少版本或版本不受支持时抛出 UnsupportedSnapshotVersion，
    字段、格式或状态不符合要求时抛出 ValueError。两种情况下都应保留原记录并停止恢复。

    这里可以检查快照内部是否一致。快照和事件是否来自同一次提交，还要由日志层核对。
    """
    envelope = loads_strict_json(text)
    if not isinstance(envelope, dict):
        raise ValueError("snapshot_invalid")
    if "format_version" not in envelope:
        raise UnsupportedSnapshotVersion("snapshot_version_missing")
    version = envelope["format_version"]
    if type(version) is not int:
        raise ValueError("snapshot_version_invalid")
    if version != _FORMAT_VERSION:
        raise UnsupportedSnapshotVersion("snapshot_version_unsupported")
    if envelope.keys() != {"format_version", "snapshot"}:
        raise ValueError("snapshot_envelope_invalid")
    try:
        result = _decode(RuntimeSnapshot, envelope["snapshot"])
        if not isinstance(result, RuntimeSnapshot):
            raise TypeError("snapshot_expected")
    except (TypeError, OverflowError) as error:
        raise ValueError("snapshot_invalid") from error
    return result
