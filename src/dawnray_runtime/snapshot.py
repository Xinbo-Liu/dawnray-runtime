"""将受信任的本地任务快照编码为 JSON，恢复时重新核对每层对象的类型与约束。"""

from dataclasses import fields, is_dataclass
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from dawnray_runtime.state import RuntimeSnapshot
from dawnray_runtime.strict_json import canonical_json_encoder, loads_strict_json

_FORMAT_VERSION = 1


class UnsupportedSnapshotVersion(ValueError):
    """缺少格式版本或版本不受支持。调用方须保留原记录并中止接管。"""


def _snapshot_fields(value: object) -> dict[str, object]:
    """按需展开当前数据类，避免在 JSON 编码前复制整棵任务树。"""
    if not is_dataclass(value) or isinstance(value, type):
        raise TypeError("snapshot_type_invalid")
    return {field.name: getattr(value, field.name) for field in fields(value)}


_encode_snapshot = canonical_json_encoder(default=_snapshot_fields)


def dumps_snapshot(snapshot: RuntimeSnapshot) -> str:
    """保留调用身份、已用额度和私有续接内容。调用方负责存储访问控制。"""
    if not isinstance(snapshot, RuntimeSnapshot):
        raise TypeError("snapshot_expected")
    return _encode_snapshot({"format_version": _FORMAT_VERSION, "snapshot": snapshot})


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
        fields_in = {key: _decode(kind, value[key]) for key, kind in schema.items()}
        decoded = expected(**fields_in)
        # 新建任务时构造器会推导初始消息数和必留索引。恢复时不能用这些默认值修补坏记录。
        if any(getattr(decoded, name) != saved for name, saved in fields_in.items()):
            raise ValueError(f"snapshot_fields_invalid:{expected.__name__}")
        return decoded
    if issubclass(expected, StrEnum) and isinstance(value, str):
        return expected(value)
    if expected is str and isinstance(value, str):
        # JSON 转义可以带入孤立代理码点，所有恢复的标识和文本都必须能再次落库。
        value.encode("utf-8")
        return value
    if type(value) is expected or (expected is float and type(value) is int):
        return value
    raise ValueError("snapshot_type_invalid")


def loads_snapshot(text: str) -> RuntimeSnapshot:
    """恢复带格式版本的完整快照。缺少版本或版本不受支持时抛出 UnsupportedSnapshotVersion。

    格式、字段或状态约束不满足时抛出 ValueError。两类错误都要求保留原记录并停止接管。
    解码只校验快照本身。快照与提交事件是否一致由日志层核对。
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
