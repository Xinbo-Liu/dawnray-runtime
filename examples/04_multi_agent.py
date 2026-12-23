"""将两个测试套件分别交给子任务统计。父任务等两份结果都返回后，再汇总通过的测试数。"""

import asyncio
import json

from _review import TEST_SUITES, summary
from _support import call, run_demo, turn

from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import ModelRequest, ModelTurn
from dawnray_runtime.state import RuntimeLimits


def respond(request: ModelRequest) -> ModelTurn:
    """子任务只读取自己的测试分片。父任务用委派时取得的编号等待对应的统计结果。"""
    if request.trace_id != "root":
        report = json.loads(request.messages[0].content_text)
        passed = sum(report["shards"])
        print(f"{report['suite']}: {passed} passed")
        return turn(answer=str(passed))

    children = [json.loads(m.content_text)["job_ref"] for m in request.messages if m.tool_ref == "agent.delegate"]
    if not children:
        return turn(*(call(f"count-{suite}", "agent.delegate", role="reader",
                           goal=json.dumps({"suite": suite, "shards": shards}))
                      for suite, shards in TEST_SUITES.items()))

    receipts = [json.loads(m.content_text) for m in request.messages if m.tool_ref == "agent.wait"]
    if not receipts:
        return turn(*(call(f"wait-{i}", "agent.wait", job_ref=ref) for i, ref in enumerate(children)))
    for receipt in receipts:
        if receipt["status"] != "completed":
            raise RuntimeError(receipt["reason"] or receipt["status"])
    passed = sum(int(receipt["result"]["answer"]) for receipt in receipts)
    answer = f"tests: {passed} passed"
    if len(receipts) != len(TEST_SUITES) or answer != summary("tests"):
        raise RuntimeError("Expected one result per suite and the full test count")
    return turn(answer=answer)


if __name__ == "__main__":
    # 父任务用三轮完成委派、等待和作答，两个子任务各用一轮。统计模型调用次数时三者都要计入。
    count = len(TEST_SUITES)
    budget = RuntimeLimits(model_calls=3 + count, tool_calls=2 * count, delegations=count, delegation_depth=1)
    asyncio.run(run_demo("Summarize the test suites for this pull request.", respond, LocalTools(), budget))
