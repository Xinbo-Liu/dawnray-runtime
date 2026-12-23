"""用独立的固定样本检查格式。否则编码器和解码器同时改变时，即使能够相互读写，也可能无法读取原快照。"""

import json
import unittest
from pathlib import Path

from dawnray_runtime import dumps_snapshot, loads_snapshot
from dawnray_runtime.snapshot import UnsupportedSnapshotVersion
from dawnray_runtime.strict_json import dumps_canonical_json


def fixture(name: str) -> str:
    """不调用当前编码器，直接读取包含模型任务和应用单项操作的 v1 样本。"""
    return (Path(__file__).parent / "fixtures" / f"{name}.json").read_text(encoding="utf-8")


class SnapshotTests(unittest.TestCase):
    """区分可恢复状态、无版本数据、未知版本和损坏的格式。"""

    def test_fixed_v1_snapshots(self):
        for name in ("native", "pending", "completed"):
            with self.subTest(name=name):
                text = fixture(name)
                state = loads_snapshot(text)
                expected = json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                self.assertEqual(dumps_snapshot(state), expected)
                self.assertEqual(state.deadline_unix, 2_000_000_000)
                if name == "native":
                    self.assertFalse(state.host_operation)
                    self.assertEqual((state.delegations, state.model_calls), (1, 2))
                    self.assertEqual(state.job("child").parent_ref, state.root_ref)
                else:
                    self.assertTrue(state.host_operation)
                    record, = state.job(state.root_ref).calls
                    self.assertEqual((record.attempts, state.tool_calls), (1, 1))
                    self.assertEqual(record.unresolved, name == "pending")
                    if name == "completed":
                        self.assertEqual(record.result.content_text, "posted")

    def test_v1_preserves_private_text_and_numeric_types(self):
        """统一编码只作用于快照外层。内嵌 JSON 必须保留原文，以免改变模型私有状态或工具回执。"""
        envelope = json.loads(fixture("completed"))
        data = envelope["snapshot"]
        job, = data["jobs"]
        job["messages"][1]["continuation_state"] = '{ "后续": [1, 1.0, "🌊"] }'
        receipt = '已提交 "文档"\n路径\\目录'
        job["messages"][2]["content_text"] = job["calls"][0]["result"]["content_text"] = receipt
        for deadline in (2_000_000_000, 2_000_000_000.125):
            with self.subTest(deadline=deadline):
                data["deadline_unix"] = deadline
                state = loads_snapshot(json.dumps(envelope))
                expected = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                self.assertEqual(dumps_snapshot(state), expected)

    def test_only_snapshot_encoding_expands_dataclasses(self):
        """快照能逐层展开数据类，普通 JSON 仍须拒绝把这些对象当作工具参数。"""
        state = loads_snapshot(fixture("native"))
        self.assertEqual(loads_snapshot(dumps_snapshot(state)), state)
        with self.assertRaises(TypeError):
            dumps_canonical_json({"job": state.jobs[0]})

    def test_unversioned_and_unknown_formats(self):
        # Beta 2 的原生状态比 Beta 1 多 host_operation，二者均未声明版本。
        envelope = json.loads(fixture("native"))
        beta2 = envelope["snapshot"]
        beta1 = beta2.copy()
        del beta1["host_operation"]
        for data in (beta1, beta2):
            with self.assertRaisesRegex(UnsupportedSnapshotVersion, "snapshot_version_missing"):
                loads_snapshot(json.dumps(data))
        for version in (-1, 0, 2):
            with self.assertRaisesRegex(UnsupportedSnapshotVersion, "snapshot_version_unsupported"):
                loads_snapshot(json.dumps({**envelope, "format_version": version}))

    def test_snapshot_rejects_unmatched_history_outside_the_current_batch(self):
        """即使任务已经结束，历史调用和回执也必须正确配对。不能等到下次请求模型才发现记录有误。"""
        envelope = json.loads(fixture("native"))
        job = envelope["snapshot"]["jobs"][1]
        job.update(status="completed", outcome_json="{}")
        goal, = job["messages"]
        call = dict(call_ref="old", tool_ref="read", arguments_json="{}")
        plan = dict(goal, role="assistant", content_text="", tool_calls=[call])
        reply = dict(goal, role="tool", tool_ref="read", tool_call_ref="old")
        for history in ([reply], [plan], [plan, reply, plan, reply], [plan, dict(reply, tool_ref="other")]):
            job["messages"] = [goal, *history]
            with self.subTest(history=history), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(envelope))
        job["messages"] = [goal, plan, reply]
        self.assertEqual(loads_snapshot(json.dumps(envelope)).job("child").messages[-1].tool_call_ref, "old")

    def test_loaded_text_must_be_writable_as_utf8(self):
        """转义的孤立代理码点不能绕过快照的 UTF-8 写入约束。"""
        envelope = json.loads(fixture("native"))
        envelope["snapshot"]["jobs"][0]["goal"] = "bad\ud800"
        with self.assertRaises(ValueError):
            loads_snapshot(json.dumps(envelope))

    def test_malformed_envelopes(self):
        envelope = json.loads(fixture("native"))
        for version in (True, False, 1.0, "1", None, [], {}):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "snapshot_version_invalid"):
                loads_snapshot(json.dumps({**envelope, "format_version": version}))
        for value in ({"format_version": 1}, {**envelope, "extra": None}):
            with self.assertRaisesRegex(ValueError, "snapshot_envelope_invalid"):
                loads_snapshot(json.dumps(value))
        for text in ("[]", "null", fixture("native").replace("{", '{"format_version":1,', 1)):
            with self.assertRaises(ValueError):
                loads_snapshot(text)

    def test_loaded_history_cannot_use_constructor_defaults(self):
        """只有新建任务时才能推算历史消息的范围。恢复时必须沿用已经保存的消息索引。"""
        for field, value in (("required_message_indices", []), ("initial_message_count", 0)):
            envelope = json.loads(fixture("native"))
            envelope["snapshot"]["jobs"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(envelope))

    def test_attempts_must_agree_with_the_persisted_budget(self):
        native = json.loads(fixture("native"))
        native["snapshot"]["jobs"][0]["model_inflight"] = True
        native["snapshot"]["model_calls"] = 0
        host = json.loads(fixture("pending"))
        host["snapshot"]["tool_calls"] = 2
        for envelope in (native, host):
            with self.subTest(host=envelope is host), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(envelope))

    def test_host_state_must_agree_with_the_saved_attempt_and_receipt(self):
        """单项操作的结束状态必须有对应回执。只改状态字段不能让结果未知的尝试变成已完成。"""
        for name, change in (
            ("pending", {"status": "completed", "outcome_json": "{}"}),
            ("pending", {"status": "blocked", "reason": "tool_calls_exhausted"}),
            ("pending", {"reason": "tool_result_unknown"}),
            ("completed", {"reason": "tool_result_unknown"}),
        ):
            envelope = json.loads(fixture(name))
            envelope["snapshot"]["jobs"][0].update(change)
            with self.subTest(name=name, change=change), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(envelope))
        for change in ({"outcome": None, "outcome_json": None}, {"rejected": True}):
            envelope = json.loads(fixture("completed"))
            envelope["snapshot"]["jobs"][0]["calls"][0]["result"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                loads_snapshot(json.dumps(envelope))
