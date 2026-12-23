"""工具声明的约束如果无法完整执行，就应在登记时被拒绝，避免模型和执行端采用不同规则。"""

import json
import unittest
from dataclasses import replace

from dawnray_runtime.catalog import FlatToolCatalog
from dawnray_runtime.tool_catalog import ToolCatalogError, ToolOperation, define_tool, validate_tool_bindings
from dawnray_runtime.tool_specs import AGENT_TOOL_SPECS


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def test_custom_catalog_and_bindings_must_be_one_to_one(self) -> None:
        """自定义目录也不能让相同名称的工具或处理器相互覆盖。"""
        for declared, bound, code in (
            (["read", "read"], ["read"], "duplicate_tool"),
            (["read"], ["read", "read"], "duplicate_binding"),
            (["read"], [], "missing_binding"),
            ([], ["read"], "unexpected_binding"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(ToolCatalogError) as error:
                    validate_tool_bindings(iter(declared), iter(bound))
                self.assertEqual((error.exception.reference, error.exception.code), ("read", code))

    async def test_builtin_parameters_respect_types_and_bounds(self) -> None:
        """整数参数不能接收布尔值，委派角色和消息页范围也必须与各自的工具定义一致。"""
        catalog = FlatToolCatalog(AGENT_TOOL_SPECS)
        valid = {"message_index": 0, "limit": 1}
        self.assertEqual(await catalog.argument_issues("agent.read_context", json.dumps(valid)), ())
        for tool, arguments, rule in (
            ("agent.read_context", {}, "required"),
            ("agent.read_context", {"message_index": False}, "type"),
            ("agent.read_context", {"message_index": 1, "limit": 0}, "minimum"),
            ("agent.read_context", {"message_index": 1, "private": True}, "additionalProperties"),
            ("agent.delegate", {"goal": "", "role": "reader"}, "minLength"),
            ("agent.delegate", {"goal": "核对", "role": "unknown"}, "enum"),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                issue, = await catalog.argument_issues(tool, json.dumps(arguments))
                self.assertEqual(issue.rule, rule)

    async def test_scalar_constraints_preserve_json_types_and_inclusive_bounds(self) -> None:
        """数值允许整数。枚举、布尔类型和长度上界分别验证。"""
        spec = define_tool(
            tool_ref="sample", description="采样",
            parameters={"type": "object", "properties": {
                "ratio": {"type": "number", "minimum": 0.5, "maximum": 1},
                "enabled": {"type": "boolean", "enum": [True]},
                "name": {"type": "string", "maxLength": 2},
            }},
        )
        catalog = FlatToolCatalog((spec,))
        for ratio in (0.5, 1):
            args = {"ratio": ratio, "enabled": True, "name": "汉字", "extra": None}
            self.assertEqual(await catalog.argument_issues("sample", json.dumps(args)), ())
        for arguments, rule in (
            ({"ratio": True}, "type"), ({"ratio": 1.1}, "maximum"), ({"enabled": 1}, "type"),
            ({"enabled": False}, "enum"), ({"name": "三个字"}, "maxLength"),
        ):
            with self.subTest(arguments=arguments):
                issue, = await catalog.argument_issues("sample", json.dumps(arguments))
                self.assertEqual(issue.rule, rule)

    def test_operation_selection_keeps_schema_and_retry_policy_together(self) -> None:
        """任务权限和委派规则只能缩小可用范围。同名定义不能借此修改参数约束或取得额外的重试权限。"""
        spec = define_tool(
            tool_ref="notes", description="笔记", selector="action",
            operations=(ToolOperation("read", recovery="safe_retry"), ToolOperation("write", delegatable=False)),
            parameters={"type": "object", "required": ["action"], "properties": {
                "action": {"type": "string", "enum": ["read", "write"]}, "id": {"type": "integer"},
            }},
        )
        read = spec.for_operations("read")
        self.assertEqual(spec.select(spec, child=True), read)
        self.assertEqual(spec.select(read, child=False), read)
        self.assertEqual(read.parameters["properties"]["action"]["enum"], ["read"])
        self.assertTrue(spec.retry_safe('{"action":"read"}'))
        self.assertFalse(spec.retry_safe('{"action":"write"}'))
        self.assertIsNone(spec.select(replace(read, operations=(ToolOperation("read"),)), child=False))
        schema = read.parameters
        schema["properties"]["id"]["minimum"] = 10
        self.assertIsNone(spec.select(replace(read, parameters_json=json.dumps(schema)), child=False))

    def test_unsupported_schema_is_rejected_at_registration(self) -> None:
        """避免把未实现的嵌套约束当成可任意填写的字段。"""
        spec = define_tool(
            tool_ref="read", description="读取",
            parameters={"type": "object", "properties": {"filters": {"type": "object"}}},
        )
        with self.assertRaises(ToolCatalogError):
            FlatToolCatalog((spec,))
