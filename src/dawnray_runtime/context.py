"""为本轮模型请求选择能放进输入上限的消息。只缩短发给模型的内容，保留快照原文供获准的任务读取。"""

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
    """按请求实际使用的 UTF-8 JSON 编码计数，转义字符和模型接续对话所需的私有数据也占空间。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _folded_message(
    message: ModelMessage, index: int, reader: ToolDefinition | None, preview_chars: int,
) -> ModelMessage:
    """用原消息的索引、字符数和摘要代替正文。如果本轮允许读取原文，再注明可用的工具名。"""
    text = message.content_text
    preview = {"head": text[:preview_chars], "tail": text[-preview_chars:]} if preview_chars and (
        len(text) > 2 * preview_chars) else {}
    receipt = _encoded({"stored_message": index, "original_characters": len(text), **preview,
        "sha256": sha256(message.content_text.encode()).hexdigest(), "content_available": False,
        **({"read_with": reader.tool_ref} if reader is not None else {})}).decode()
    return replace(message, content_text=receipt, continuation_state=None)


@dataclass(frozen=True, slots=True)
class ModelRequestContext:
    """应用可以为本轮补充消息或调整工具结果的显示内容。原消息、角色和调用标识仍由引擎保存。"""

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
    """同时保留发给模型的请求和折叠、移出的消息索引。登记尝试或记录容量不足时，引擎会保存这些索引。"""

    request: ModelRequest
    folded_message_indices: tuple[int, ...]
    omitted_message_indices: tuple[int, ...]

    def compact(self, job: RuntimeJob, tools: tuple[ToolDefinition, ...], context: ModelRequestContext,
                capacity: ModelInputCapacity | None) -> "ModelContextProjection":
        """根据模型提供方实际测得的容量继续压缩。若索引没有变化，就保留原请求及其输出约束。"""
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
    """在原位置用一条索引代替整批工具调用和结果，其他消息的顺序与内容保持不变。"""
    return ModelMessage(role=MessageRole.SYSTEM, content_text=_encoded({
        "stored_messages": indices, "content_available": False,
        **({"read_with": reader.tool_ref} if reader is not None else {})}).decode())


def project_model_request(
    job: RuntimeJob, tools: tuple[ToolDefinition, ...], maximum_bytes: int,
    *, context: ModelRequestContext = _EMPTY_CONTEXT, capacity: ModelInputCapacity | None = None,
) -> ModelContextProjection:
    """根据可用空间构建本轮请求，沿用此前保存的索引，保证仍能按原位置找到被折叠的消息。

    如果本轮允许读取原文，先按消息、工具定义和模型私有数据编码后的 UTF-8 字节数估算大小。
    超过 maximum_bytes 的八分之七时，先折叠较早的正文，再尝试用索引替换整批旧调用和结果，
    目标是降到上限的一半。仍超过八分之七时，才考虑最近的工具结果和前一轮问答。
    最近的问答可以保留首尾预览，空间不足时再缩短。首次加入索引和读取工具后，总大小必须减小。

    模型提供方若报告令牌超限，改按可用输入与实测输入的比例压缩。必需的消息和本轮补充的上下文
    始终保留。没有读取工具时只显示已有索引，省略工具名。生成结构化回答时同样沿用已有索引，
    不再折叠新资料或提供工具。适配器负责核对转换为提供方协议后的实际大小。
    """
    if context.response_schema_json is not None:
        # 生成结构化回答时，模型没有下一轮机会读取原文。移除工具定义，也就不会再折叠新的资料。
        tools = ()
    elif context.deferred_tools:
        tools = tuple(tool for tool in tools if tool.tool_ref not in context.deferred_tools)
    groups = model_message_groups(job.messages)
    folded, omitted = set(job.folded_message_indices), set(job.omitted_message_indices)
    reader = next((tool for tool in tools if tool.tool_ref == _CONTEXT.tool_ref), None)
    # 先核对所有调用和结果是否配对，再决定本轮显示哪些内容。隐藏消息仍留在快照的原位置。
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
    # 最近一次问答通常与当前问题直接相关，尽量保留全文。过长时仍可按索引分页读取。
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
    # 在折叠前按原文识别重复页。这样恢复时，即使最新页已折叠，旧副本仍能指向它。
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
    # 应用临时补充的工具消息没有快照索引，但会占用本轮模型输入的空间。
    if context.host_observation is not None:
        total += sum(len(_encoded(asdict(message))) + 1
                     for message in context.host_observation.exchange(job.messages))
    high, low = maximum_bytes * 7 // 8, maximum_bytes // 2
    latest = batches[-1] if batches else ()
    pending_feedback = (len(job.messages) - 1 if job.messages[-1].role is MessageRole.TOOL
                        and job.messages[-1].tool_ref in {"answer_feedback", TRUNCATED_OUTPUT.tool_ref} else None)

    def fold(indices: tuple[int, ...]) -> None:
        """同一批消息一起折叠，只替换允许缩短的正文，保留工具参数和必需的初始输入。"""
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
        """用一条索引替换整批旧调用和回执，防止模型只看到请求或只看到结果。"""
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
        # 按提供方使用同一模板测出的令牌数估算压缩比例。能否发送，仍要由提供方重新检查。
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
            # 首尾预览只按字节上限取舍，确保下次用同一组索引构建请求时得到相同内容。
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
    # 折叠过程中只估算大小。发送前再用最终的消息、工具定义和输出约束计算完整请求的字节数。
    record = asdict(request, dict_factory=native_request_fields)
    if record.pop("host_observation", None) is not None:
        record["messages"] = [asdict(message) for message in request.provider_messages()]
    if len(_encoded(record)) > maximum_bytes:
        raise ModelInputTooLarge("model_input_too_large")
    return ModelContextProjection(request, tuple(sorted(folded)), tuple(sorted(omitted)))


def read_context_page(job: RuntimeJob, index: int, start: int, limit: int) -> str:
    """只返回当前任务的原文和公开调用参数。模型接续对话所需的私有数据不能出现在工具结果中。"""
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
