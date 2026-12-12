"""按中立请求的 UTF-8 JSON 容量投影消息。保留原消息供授权回读。"""

import json
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from dawnray_runtime.errors import ModelInputTooLarge
from dawnray_runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelInputCapacity,
    ModelMessage,
    ModelRequest,
    StructuredModelRequest,
    ToolDefinition,
    model_message_groups,
    native_request_fields,
)
from dawnray_runtime.state import TRUNCATED_OUTPUT, RuntimeJob
from dawnray_runtime.tool_specs import _CONTEXT

_NOTICE = ModelMessage(role=MessageRole.SYSTEM,
    content_text="折叠回执只是原消息的索引，不是原文或结论；未回读的内容不能视为已核实。")


def _encoded(value: object) -> bytes:
    """与中立请求相同的 UTF-8 JSON 口径，包含转义及模型私有续接大小。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _folded_message(
    message: ModelMessage, index: int, reader: ToolDefinition | None, preview_chars: int,
) -> ModelMessage:
    """以原索引、字符数和摘要标识正文，有回读工具时附上工具名。"""
    text = message.content_text
    preview = {"head": text[:preview_chars], "tail": text[-preview_chars:]} if preview_chars and (
        len(text) > 2 * preview_chars) else {}
    receipt = _encoded({"stored_message": index, "original_characters": len(text), **preview,
        "sha256": sha256(message.content_text.encode()).hexdigest(), "content_available": False,
        **({"read_with": reader.tool_ref} if reader is not None else {})}).decode()
    return replace(message, content_text=receipt, continuation_state=None)


@dataclass(frozen=True, slots=True)
class ModelRequestContext:
    """本次调用的动态消息与工具正文投影。消息角色、工具身份和持久原文归执行器所有。"""

    messages: tuple[ModelMessage, ...] = ()
    tool_texts: tuple[tuple[int, str], ...] = ()
    response_schema_json: str | None = None
    host_observation: HostToolObservation | None = None
    superseded_exchanges: frozenset[int] = frozenset()
    deferred_tools: frozenset[str] = frozenset()
    page_readers: frozenset[str] = frozenset()


_EMPTY_CONTEXT = ModelRequestContext()


@dataclass(frozen=True, slots=True)
class ModelContextProjection:
    """单次请求及其折叠、移出索引。执行器将索引随尝试开始或容量失败步骤保存。"""

    request: ModelRequest
    folded_message_indices: tuple[int, ...]
    omitted_message_indices: tuple[int, ...]

    def compact(self, job: RuntimeJob, tools: tuple[ToolDefinition, ...], context: ModelRequestContext,
                capacity: ModelInputCapacity | None) -> "ModelContextProjection":
        """按实测容量继续缩减投影。索引不变时保留原请求及其输出约束。"""
        if (isinstance(self.request, StructuredModelRequest) or capacity is None
                or capacity.context_tokens <= capacity.output_tokens):
            return self
        source = replace(job, folded_message_indices=self.folded_message_indices,
                         omitted_message_indices=self.omitted_message_indices)
        candidate = project_model_request(source, tools, self.request.max_input_bytes,
                                          context=context, capacity=capacity)
        if (candidate.folded_message_indices == self.folded_message_indices
                and candidate.omitted_message_indices == self.omitted_message_indices):
            return self
        return candidate


def _batch_receipt(indices: tuple[int, ...], reader: ToolDefinition | None) -> ModelMessage:
    """在原交换位置放置整批回读索引，保留其余消息的顺序与表达。"""
    return ModelMessage(role=MessageRole.SYSTEM, content_text=_encoded({
        "stored_messages": indices, "content_available": False,
        **({"read_with": reader.tool_ref} if reader is not None else {})}).decode())


def project_model_request(
    job: RuntimeJob, tools: tuple[ToolDefinition, ...], maximum_bytes: int,
    *, context: ModelRequestContext = _EMPTY_CONTEXT, capacity: ModelInputCapacity | None = None,
) -> ModelContextProjection:
    """复用持久投影索引，按完整交换压缩请求，原消息通过授权回读。

    有回读工具时，按消息、工具和私有续接的 UTF-8 JSON 字节计算容量。超过 maximum_bytes 的
    八分之七时先折叠较早正文，再尝试整批移出旧交换，目标为预算的一半。仍超高水位时，
    再折叠最近工具交换和受优先保留的前文问答。必要消息保持完整。首次引入回执须取得净节省。
    精确分词超限时，按可用输入与实测输入的比例缩减。最近问答可保留首尾预览，高水位下继续缩短。
    单次请求的必要上下文不参与折叠。无回读工具时只渲染已保存的索引，回执不带工具名。
    结构化交付沿用已保存的索引，不再折叠新材料或开放工具。最终协议大小由模型适配器校验。
    """
    if context.response_schema_json is not None:
        # 结构化交付没有回读轮次。避免工具目录挤占正文预算或使证据在交付前被折叠。
        tools = ()
    elif context.deferred_tools:
        tools = tuple(tool for tool in tools if tool.tool_ref not in context.deferred_tools)
    groups = model_message_groups(job.messages)
    folded, omitted = set(job.folded_message_indices), set(job.omitted_message_indices)
    reader = next((tool for tool in tools if tool.tool_ref == _CONTEXT.tool_ref), None)
    # 先核对完整交换，再确定本次可见范围。隐藏正文仍按原索引保存在快照中。
    hidden: set[int] = set()
    if superseded := context.superseded_exchanges:
        required = set(job.required_message_indices)
        eligible = {g[0] for g in groups if g[0] >= job.initial_message_count
                    and job.messages[g[0]].role is MessageRole.ASSISTANT
                    and required.isdisjoint(g)}
        if not superseded <= eligible:
            raise ValueError("runtime_superseded_exchange_invalid")
        hidden = {i for g in groups if g[0] in superseded for i in g}
        groups = tuple(g for g in groups if g[0] not in superseded)
    overrides = dict(context.tool_texts)
    if any(not job.initial_message_count <= i < len(job.messages) or job.messages[i].role is not MessageRole.TOOL
           for i in overrides):
        raise ValueError("runtime_response_tool_projection_invalid")
    anchor = job.required_message_indices[0]
    last_answer = next((i for i in reversed(range(anchor)) if job.messages[i].role is MessageRole.ASSISTANT
                        and not job.messages[i].tool_calls), None)
    antecedents: set[int] = set()
    if last_answer is not None:
        antecedents.add(last_answer)
        question = next((i for i in reversed(range(last_answer)) if job.messages[i].role is MessageRole.USER), None)
        if question is not None:
            antecedents.add(question)
    # 极长的前文仍可从原索引分页回读。普通长度的最近交付优先保持完整。
    preview_chars = min(256, maximum_bytes // 1024)
    recent = {i for i in antecedents if len(job.messages[i].content_text.encode()) <= maximum_bytes // 8}
    messages: list[ModelMessage | None] = [None] * len(job.messages)
    batches = []
    for indices in groups:
        first = indices[0]
        batch = bool(job.messages[first].tool_calls)
        if omitted.intersection(indices):
            if not batch or not omitted.issuperset(indices):
                raise ValueError("runtime_context_omitted_batch_invalid")
            messages[first] = _batch_receipt(indices, reader)
            continue
        if batch:
            batches.append(indices)
        for index in indices:
            message = job.messages[index]
            if index in folded:
                message = _folded_message(message, index, reader, preview_chars if index in antecedents else 0)
            elif index in overrides:
                message = replace(message, content_text=overrides[index])
            elif index >= job.initial_message_count and message.tool_calls and message.content_text:
                message = replace(message, content_text="")
            messages[index] = message
    # 按折叠前的页面内容去重，恢复时已折叠的最新页仍可作为旧副本的引用目标。
    latest_results: dict[tuple[str | None, str], int] = {}
    for index in reversed(range(job.initial_message_count, len(messages))):
        reply = messages[index]
        if (reply is None or reply.role is not MessageRole.TOOL
                or (reply.tool_ref != _CONTEXT.tool_ref and reply.tool_ref not in context.page_readers)):
            continue
        page = overrides.get(index, job.messages[index].content_text)
        latest_index = latest_results.setdefault((reply.tool_ref, page), index)
        if latest_index != index and index not in folded:
            pointer = _encoded({"same_page_as_message": latest_index}).decode()
            if len(pointer) < len(reply.content_text):
                messages[index] = replace(reply, content_text=pointer)
    plain_tools = tuple(tool for tool in tools if tool is not reader)
    sizes = [len(_encoded(asdict(message))) + 1 if message is not None else 0 for message in messages]
    base = len(_encoded({"trace_id": job.job_ref, "messages": [], "tools": [asdict(tool) for tool in plain_tools],
                         "max_input_bytes": maximum_bytes}))
    had_receipts = bool((folded | omitted) - hidden)
    total = base - 1 + sum(sizes) + sum(
        len(_encoded(asdict(message))) + 1 for message in context.messages)
    # 宿主工具帧不占用持久索引，仍按实际消息计入投影预算。
    if context.host_observation is not None:
        total += sum(len(_encoded(asdict(message))) + 1
                     for message in context.host_observation.exchange(job.messages))
    high, low = maximum_bytes * 7 // 8, maximum_bytes // 2
    latest = batches[-1] if batches else ()
    pending_feedback = (len(job.messages) - 1 if job.messages[-1].role is MessageRole.TOOL
                        and job.messages[-1].tool_ref in {"answer_feedback", TRUNCATED_OUTPUT.tool_ref} else None)

    def fold(indices: tuple[int, ...]) -> None:
        """同一交换的可折叠正文一起形成回执，不改工具参数或必要初始输入。"""
        nonlocal total
        for index in indices:
            original = job.messages[index]
            if (index in folded or index in omitted or index in job.required_message_indices
                    or index == pending_feedback or original.role is MessageRole.SYSTEM or original.tool_calls):
                continue
            receipt = _folded_message(original, index, reader, preview_chars if index in antecedents else 0)
            size = len(_encoded(asdict(receipt))) + 1
            if size < sizes[index]:
                total += size - sizes[index]
                messages[index], sizes[index] = receipt, size
                folded.add(index)

    def omit_old_batches() -> None:
        """旧交换整体换为回执。不能留下孤立调用或孤立工具结果。"""
        nonlocal total
        for indices in batches[:-1]:
            if total <= target:
                break
            if omitted.intersection(indices) or set(indices).intersection(job.required_message_indices):
                continue
            receipt = _batch_receipt(indices, reader)
            size = len(_encoded(asdict(receipt))) + 1
            previous = sum(sizes[index] for index in indices)
            if size >= previous:
                continue
            total += size - previous
            for index in indices:
                messages[index], sizes[index] = None, 0
            messages[indices[0]], sizes[indices[0]] = receipt, size
            omitted.update(indices)
            folded.difference_update(indices)

    if reader is not None and (had_receipts or capacity is not None or total > high):
        before = total
        before_messages = messages.copy() if not had_receipts else []
        total += len(_encoded(asdict(_NOTICE))) + 1 + len(_encoded(asdict(reader))) + bool(plain_tools)
        if had_receipts:
            before = total
        # 比例使用提供方的同模板分词回执。候选是否可派发仍由提供方精确核对。
        target = (before * max(0, capacity.context_tokens - capacity.output_tokens) // capacity.input_tokens
                  if capacity is not None else low)
        if capacity is not None or total > high:
            for indices in groups:
                if total <= target:
                    break
                if indices != latest and recent.isdisjoint(indices):
                    fold(indices)
            omit_old_batches()
            pressure = target if capacity is not None else high
            if total > pressure:
                fold(latest)
            for index in sorted(recent):
                if total > pressure:
                    fold((index,))
            # 首尾预览只受字节预算约束，同一组持久索引在下一次派发时应生成相同内容。
            for index in sorted(antecedents & folded):
                if total > high:
                    receipt = _folded_message(job.messages[index], index, reader, 0)
                    size = len(_encoded(asdict(receipt))) + 1
                    total += size - sizes[index]
                    messages[index], sizes[index] = receipt, size
        if not had_receipts and total >= before:
            messages = before_messages
            folded, omitted = set(job.folded_message_indices), set(job.omitted_message_indices)
    if job.messages[anchor].role not in {MessageRole.USER, MessageRole.SYSTEM}:
        anchor = next((index for index, message in enumerate(job.messages)
                       if message.role is not MessageRole.SYSTEM), len(job.messages))
    visible = tuple(message for message in messages[:anchor] if message is not None) + context.messages + tuple(
        message for message in messages[anchor:] if message is not None)
    visible_receipts = bool((folded | omitted) - hidden)
    if visible_receipts:
        visible = (_NOTICE, *visible)
    if context.response_schema_json is not None:
        request: ModelRequest = StructuredModelRequest(
            trace_id=job.job_ref, messages=visible, max_input_bytes=maximum_bytes,
            response_schema_json=context.response_schema_json, host_observation=context.host_observation,
        )
    else:
        request = ModelRequest(trace_id=job.job_ref, messages=visible,
            tools=tools if visible_receipts else plain_tools, max_input_bytes=maximum_bytes,
            host_observation=context.host_observation)
    # 折叠使用增量估算。派发前按实际发送的消息、定义和输出约束统一核算中立请求。
    record = asdict(request, dict_factory=native_request_fields)
    if record.pop("host_observation", None) is not None:
        record["messages"] = [asdict(message) for message in request.provider_messages()]
    if len(_encoded(record)) > maximum_bytes:
        raise ModelInputTooLarge("model_input_too_large")
    return ModelContextProjection(request, tuple(sorted(folded)), tuple(sorted(omitted)))


def read_context_page(job: RuntimeJob, index: int, start: int, limit: int) -> str:
    """只读当前任务原正文与公开调用参数。适配器私有续接不会成为工具结果。"""
    message = job.messages[index]
    text = message.content_text
    if message.tool_calls:
        text = _encoded({"content_text": text, "tool_calls": [asdict(call) for call in message.tool_calls]}).decode()
    if start > len(text):
        raise ValueError("runtime_context_offset_invalid")
    end = min(len(text), start + limit)
    return _encoded({"message_index": index, "role": message.role.value, "tool_ref": message.tool_ref,
        "tool_call_ref": message.tool_call_ref, "text": text[start:end], "start": start,
        "next_start": end if end < len(text) else None, "total_characters": len(text),
        **({"delivered": False} if index >= job.initial_message_count
           and message.role is MessageRole.ASSISTANT else {}),
        "sha256": sha256(text.encode()).hexdigest()}).decode()
