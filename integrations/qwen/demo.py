"""本地 Qwen 生成一次只读工具计划，两个独立执行器从同一 SQLite 文件取得回执。"""

import argparse
import asyncio
import re
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, GenerationConfig

from dawnray_runtime.execution import ToolExecutor
from dawnray_runtime.native_model import read_json_object

CHECKS = {"lint": "5,000 files checked", "tests": "128 passed", "build": "wheel built"}
TOOL = {
    "name": "read_check",
    "description": "Read a CI check result for a pull request.",
    "parameters": {
        "type": "object",
        "properties": {"check": {"type": "string", "enum": list(CHECKS)}},
        "required": ["check"],
    },
}


def generate(directory: Path, check: str) -> str:
    """从本地 safetensors 加载模型，贪心解码，仅返回本次生成的内容。"""
    path = directory.resolve(strict=True)
    tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, use_safetensors=True, dtype=torch.float32,
    ).eval()
    inputs = tokenizer.apply_chat_template(
        [{"role": "user", "content": f"Call read_check to fetch the {check} result."}],
        tools=[{"type": "function", "function": TOOL}], add_generation_prompt=True,
        return_tensors="pt", return_dict=True,
    )
    config = GenerationConfig(max_new_tokens=64, do_sample=False, eos_token_id=tokenizer.eos_token_id,
                              pad_token_id=tokenizer.pad_token_id)
    tokens = model.generate(**inputs, generation_config=config)[0, inputs.input_ids.shape[1]:]
    if tokens[-1].item() != tokenizer.eos_token_id:
        raise ValueError("Incomplete model response")
    return tokenizer.decode(tokens[:-1])


def validate(reply: str, check: str) -> tuple[str, dict[str, object]]:
    """只接收一条完整调用，拒绝计划外的工具、参数、重复键和附加正文。"""
    match = re.fullmatch(r"\s*<tool_call>(.*?)</tool_call>\s*", reply, re.DOTALL)
    if not match:
        raise ValueError("Expected one tool call")
    plan = read_json_object(match[1])
    name, arguments = plan.get("name"), plan.get("arguments")
    if (plan.keys() != {"name", "arguments"} or not isinstance(name, str) or name != TOOL["name"]
            or not isinstance(arguments, dict) or check not in CHECKS or arguments != {"check": check}):
        raise ValueError("Unexpected tool or arguments")
    return name, arguments


async def demo(path: Path, name: str, arguments: dict[str, object]) -> None:
    """模拟宿主重新交付同一次读取，核对实际执行次数和两次返回值。"""
    calls = []
    check = str(arguments["check"])

    async def read(reference: str) -> str:
        """工具只读本地测试数据。"""
        calls.append(reference)
        return CHECKS[check]

    async def run() -> str:
        """由应用提供业务身份，模型无权指定执行标识或恢复策略。"""
        return await ToolExecutor(path).execute(
            scope="local-ci", key=f"pr-42/{check}", tool=name, arguments=arguments,
            invoke=read, recovery="safe_retry",
        )

    first, replay = await run(), await run()
    if len(calls) != 1 or first != replay or first != CHECKS[check]:
        raise RuntimeError("The saved result was not reused")
    print(f"{name}({check}) returned {first}. Two deliveries, {len(calls)} tool invocation.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run local Qwen on a read-only CI fixture.")
    parser.add_argument("model_dir", type=Path)
    parser.add_argument("--check", choices=CHECKS, default="tests")
    args = parser.parse_args()
    tool, params = validate(generate(args.model_dir, args.check), args.check)
    with TemporaryDirectory() as temp:
        asyncio.run(demo(Path(temp) / "calls.db", tool, params))
