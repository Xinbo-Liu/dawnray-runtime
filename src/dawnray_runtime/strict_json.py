"""消息、工具参数和快照使用同一套 JSON 规则，让恢复时的内容比对与保存时的编码一致。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import NoReturn

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


class StrictJsonError(ValueError):
    """JSON 输入未通过严格检查。异常消息省略原始输入，避免泄露其中的业务数据。"""


def canonical_json_encoder(*, default: Callable[[object], object] | None = None) -> Callable[[object], str]:
    """按对象转换方式复用编码器，使键顺序、数值和 UTF-8 编码规则保持一致。"""
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
                               default=default)

    def encode(value: object) -> str:
        """按固定键顺序编码，保留有限浮点数的类型，拒绝非有限数和无效的 Unicode 字符。"""
        text = encoder.encode(value)
        if not text.isascii():
            text.encode("utf-8")
        return text

    return encode


dumps_canonical_json = canonical_json_encoder()


def loads_strict_json(text: object) -> object:
    """解析 JSON 文本。遇到重复键、非有限数或超出解析器处理能力的嵌套结构时拒绝输入。"""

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
    """在键值对转成字典之前检查重复键，避免后一个值悄悄覆盖前一个值。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJsonError("严格 JSON object 含重复 key")
        result[key] = value
    return result


def _parse_finite_float(value: str) -> float:
    """转换浮点数时拒绝指数溢出。有限值仍按标准浮点精度处理，极小值允许下溢。"""

    result = float(value)
    if not math.isfinite(result):
        raise StrictJsonError("严格 JSON 不允许非有限数值")
    return result


def _reject_non_finite_constant(_value: str) -> NoReturn:
    """拒绝 Python JSON 解码器额外接受的非标准数值常量。"""

    raise StrictJsonError("严格 JSON 不允许非有限数值")
