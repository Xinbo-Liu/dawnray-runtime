"""解析及稳定编码模型消息、工具参数和快照的 JSON。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import NoReturn

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


class StrictJsonError(ValueError):
    """表示 JSON 输入违反严格解析或来源读取合同。消息不包含原始输入。"""


def canonical_json_encoder(*, default: Callable[[object], object] | None = None) -> Callable[[object], str]:
    """为每种对象转换规则创建可复用的编码器，共用排序、数值和 UTF-8 约束。"""
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
                               default=default)

    def encode(value: object) -> str:
        """按固定顺序编码，保留有限浮点数的类型，拒绝非有限数和非法 Unicode。"""
        text = encoder.encode(value)
        if not text.isascii():
            text.encode("utf-8")
        return text

    return encode


dumps_canonical_json = canonical_json_encoder()


def loads_strict_json(text: object) -> object:
    """解析不允许重复 key、非有限数及解析器结构容量溢出的 JSON 文本。"""

    if not isinstance(text, str):
        raise StrictJsonError("严格 JSON 输入必须是文本")
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except StrictJsonError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise StrictJsonError("严格 JSON 文本无法解析") from exc


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """把 JSON object pair 序列转换为不允许重复 key 的字典。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJsonError("严格 JSON object 含重复 key")
        result[key] = value
    return result


def _parse_finite_float(value: str) -> float:
    """在数值 token 转换时拒绝指数溢出，有限值保留标准浮点精度与下溢语义。"""

    result = float(value)
    if not math.isfinite(result):
        raise StrictJsonError("严格 JSON 不允许非有限数值")
    return result


def _reject_non_finite_constant(_value: str) -> NoReturn:
    """拒绝 Python JSON 解码器额外接受的非标准数值常量。"""

    raise StrictJsonError("严格 JSON 不允许非有限数值")
