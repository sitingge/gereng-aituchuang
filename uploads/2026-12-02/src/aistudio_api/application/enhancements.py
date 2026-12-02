"""网关增强能力：抗截断（自动续写）与假流式（伪 SSE）。

* 抗截断：上游命中 ``MAX_TOKENS`` 时，把已产出的内容当作助手历史，再追加一条
  「继续」指令重新请求，直到拿到正常结束或达到轮数上限，最后把多轮文本拼成一份结果。
* 假流式：上游用非流式拿到完整结果，再由网关按固定长度切片、以 SSE 逐块推送，
  用于「必须 stream=true 才肯用」的客户端，同时天然获得抗截断与稳定重试。

两者都可通过 config.yaml ``enhancements`` 段、单次请求字段、以及模型名后缀
（``-nt`` / ``-fake`` / ``-nt-fake`` / ``-no-nt`` / ``-no-fake``）控制。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
    GeminiUsageMetadata,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("enhancements")

# 模型名后缀 → 能力开关（从右往左剥离，可叠加；中文后缀为主，英文后缀保留兼容）
MODEL_SUFFIX_FLAGS: dict[str, dict[str, bool]] = {
    # 中文（对外展示）
    "-流式": {"fake_stream": False, "force_stream": True},
    "-假流式": {"fake_stream": True, "force_stream": False},
    "-抗截断": {"anti_truncation": True},
    "-不抗截断": {"anti_truncation": False},
    # 英文（兼容旧调用）
    "-nt": {"anti_truncation": True},
    "-no-nt": {"anti_truncation": False},
    "-fake": {"fake_stream": True},
    "-no-fake": {"fake_stream": False},
    "-stream": {"fake_stream": False, "force_stream": True},
    "-no-stream": {"force_stream": False},
}

# 对外暴露的模型变体（模型列表里每个对话模型生成三条，后缀用中文）
MODEL_VARIANTS: tuple[tuple[str, str, str], ...] = (
    ("流式", "流式", "真流式：上游 SSE 直通，首包快、适合聊天"),
    ("假流式", "假流式", "假流式：上游非流式取全量，网关切片成 SSE，稳定但首包慢"),
    ("抗截断", "抗截断", "抗截断：正文走函数调用参数输出，单次请求、不续写"),
)

DEFAULT_CONTINUE_PROMPT = "请紧接着上文被截断的位置继续输出，不要重复已经写过的内容。"


@dataclass(slots=True)
class EnhancementFlags:
    """一次请求实际生效的增强开关。"""

    anti_truncation: bool = True
    # tool_output = 让模型把正文写进函数调用参数（单次请求，不续写）；
    # text = 旧做法：截断后追加消息续写
    mode: str = "tool_output"
    tool_name: str = "output_text"
    max_rounds: int = 0
    continue_prompt: str = DEFAULT_CONTINUE_PROMPT
    # 抗截断开启时默认丢掉下游传入的 maxOutputTokens 上限，
    # 因为上游把思维链也计入该上限，很容易「想完就没了」。
    drop_max_tokens: bool = True
    fake_stream: bool = False
    force_stream: bool = False
    chunk_chars: int = 24
    chunk_delay_ms: int = 0
    model_hint: str = ""
    sources: list[str] = field(default_factory=list)

    @property
    def has_any(self) -> bool:
        return self.anti_truncation or self.fake_stream


def _config_section() -> tuple[dict[str, object], dict[str, object]]:
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
    )

    try:
        raw = get_configured_enhancements()
    except Exception:
        raw = {}
    at = raw.get("anti_truncation")
    fs = raw.get("fake_stream")
    return (
        at if isinstance(at, dict) else {},
        fs if isinstance(fs, dict) else {},
    )


def apply_flags_to_request(req: object, flags: EnhancementFlags) -> object:
    """按增强开关调整请求：抗截断开启时丢弃下游的 maxOutputTokens 上限。

    上游（AI Studio）会把思维链 token 计入 maxOutputTokens，客户端传 600 时
    经常「思考完就没了」，表现为正文被截断。这里默认去掉该上限，
    让模型自己决定输出长度，再配合续写兜底。
    """
    if not flags.anti_truncation or not flags.drop_max_tokens:
        return req
    generation_config = getattr(req, "generationConfig", None)
    if generation_config is None:
        return req
    if getattr(generation_config, "maxOutputTokens", None) is None:
        return req
    updated = generation_config.model_copy(update={"maxOutputTokens": None})
    return req.model_copy(update={"generationConfig": updated})


CONTINUE_TOOL_DESCRIPTION = (
    "继续输出工具。当本轮回答尚未写完、但已经接近输出长度上限时调用它，"
    "调用后立即结束本轮输出；网关会自动把已输出内容与后续内容无缝拼接，"
    "其间不要重复已经写过的内容，也不要输出任何解释或道歉。"
    "回答已经完整时绝对不要调用本工具。"
)

OUTPUT_TOOL_DESCRIPTION = (
    "输出正文工具。请把你对用户的完整回答放进本工具的 content 参数里一次性写完，"
    "不要在工具调用之外再输出任何正文。content 里必须是被截断风险不敏感的完整答案："
    "可以包含 markdown、代码块、分段，但不要包含任何“我将调用工具”之类的说明。"
    "这是唯一的正文出口，写完即视为回答结束。"
)

OUTPUT_TOOL_INSTRUCTION = (
    "【输出方式】本轮必须通过 `{tool}` 工具输出正文：把完整回答写进它的 content 参数，"
    "不要直接输出正文文本。一次写完，不要分片，不要在 content 之外重复内容。"
)

CONTINUE_TOOL_INSTRUCTION = (
    "【输出长度协作规则】当你判断回答较长、可能在本轮写不完时，"
    "请在接近长度上限前调用 `{tool}` 工具暂停本轮，下一轮会被自动接上继续输出；"
    "调用后不要写任何说明文字，也不要回顾上文。"
)


def _output_tool_declaration(name: str) -> dict[str, object]:
    return {
        "name": name,
        "description": OUTPUT_TOOL_DESCRIPTION,
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "content": {
                    "type": "STRING",
                    "description": "对用户的完整回答正文（可含 markdown/代码块），一次性写完。",
                }
            },
            "required": ["content"],
        },
    }


def inject_output_tool(
    req: object, flags: EnhancementFlags
) -> tuple[object, str | None]:
    """注入「正文走函数调用参数」的工具声明，返回 (新请求, 生效的工具名)。

    不注入的情况（自动退回普通文本输出）：
    - 抗截断关闭、模式不是 tool_output、或没配置工具名；
    - 客户端把 toolConfig 设成 NONE（模型被禁止调用工具）；
    - 已有同名声明。
    """
    mode = (flags.mode or "").strip().lower()
    if (
        not flags.anti_truncation
        or mode not in ("tool_output", "tool")
        or not flags.tool_name
    ):
        return req, None
    tool_config = getattr(req, "toolConfig", None)
    if isinstance(tool_config, dict):
        calling = tool_config.get("functionCallingConfig")
        if (
            isinstance(calling, dict)
            and str(calling.get("mode") or "").upper() == "NONE"
        ):
            return req, None

    from aistudio_api.api.schemas import GeminiTool

    tools = list(getattr(req, "tools", None) or [])
    declaration = _output_tool_declaration(flags.tool_name)
    for tool in tools:
        decls = getattr(tool, "functionDeclarations", None)
        if isinstance(decls, list) and any(
            isinstance(item, dict) and item.get("name") == flags.tool_name
            for item in decls
        ):
            return req, flags.tool_name

    merged = False
    for index, tool in enumerate(tools):
        decls = getattr(tool, "functionDeclarations", None)
        if isinstance(decls, list):
            tools[index] = tool.model_copy(
                update={"functionDeclarations": [*decls, declaration]}
            )
            merged = True
            break
    if not merged:
        tools = [*tools, GeminiTool(functionDeclarations=[declaration])]

    updates: dict[str, object] = {"tools": tools}
    if not isinstance(tool_config, dict):
        updates["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
    new_req = req.model_copy(update=updates)
    logger.debug("已注入正文输出工具: %s", flags.tool_name)
    return new_req, flags.tool_name


def inject_output_instruction(req: object, flags: EnhancementFlags) -> object:
    """在 systemInstruction 末尾补一条「正文必须走工具参数」的规则。"""
    mode = (flags.mode or "").strip().lower()
    if (
        not flags.anti_truncation
        or mode not in ("tool_output", "tool")
        or not flags.tool_name
    ):
        return req
    from aistudio_api.api.schemas import GeminiContent, GeminiPart

    text = OUTPUT_TOOL_INSTRUCTION.format(tool=flags.tool_name)
    current = getattr(req, "systemInstruction", None)
    if current is None:
        content = GeminiContent(role="system", parts=[GeminiPart(text=text)])
    else:
        parts = [*list(getattr(current, "parts", []) or []), GeminiPart(text=text)]
        content = current.model_copy(update={"parts": parts})
    return req.model_copy(update={"systemInstruction": content})


def args_to_text(args: object) -> str:
    """从函数调用参数里取出正文（兼容 dict / JSON 字符串 / 裸字符串）。"""
    if isinstance(args, str):
        stripped = args.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            import json

            try:
                parsed = json.loads(stripped)
            except Exception:
                return args
            if isinstance(parsed, dict):
                for key in ("content", "text", "answer", "output", "result", "message"):
                    value = parsed.get(key)
                    if isinstance(value, str) and value.strip():
                        return value
                for value in parsed.values():
                    if isinstance(value, str) and value.strip():
                        return value
            return args
        return args
    if isinstance(args, dict):
        for key in ("content", "text", "answer", "output", "result", "message"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for value in args.values():
            if isinstance(value, str) and value.strip():
                return value
    return ""


def response_output_text(resp: object, tool_name: str | None) -> str | None:
    """取出模型写进正文工具参数的完整文本；没调用返回 None。"""
    if not tool_name:
        return None
    chunks: list[str] = []
    for part in response_parts(resp):
        if not part_is_continue_call(part, tool_name):
            continue
        call = getattr(part, "functionCall", None)
        text = args_to_text(getattr(call, "args", None))
        if text:
            chunks.append(text)
    if not chunks:
        return None
    return "".join(chunks)


def apply_output_tool_result(resp: object, tool_name: str | None) -> object:
    """把「正文工具调用」换成普通文本 part，客户端只会看到正文。

    没有调用该工具时原样返回（模型不配合就直接用普通文本）。
    """
    if not tool_name:
        return resp
    tool_text = response_output_text(resp, tool_name)
    if tool_text is None:
        return resp

    new_candidates = []
    for candidate in getattr(resp, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        parts = list(getattr(content, "parts", []) or [])
        kept = [part for part in parts if not part_is_continue_call(part, tool_name)]
        # 保留模型在调用前的可见正文（一般是空的），再追加工具里的正文
        preamble = "".join(
            str(getattr(part, "text", "") or "")
            for part in kept
            if getattr(part, "text", None) and not getattr(part, "thought", False)
        )
        text_all = (preamble + tool_text) if preamble.strip() else tool_text
        signature = ""
        for part in kept:
            if getattr(part, "thoughtSignature", None) and not getattr(
                part, "text", None
            ):
                signature = str(part.thoughtSignature)
                break
        from aistudio_api.api.response_models import GeminiPartResponse

        rebuilt = [
            part
            for part in kept
            if getattr(part, "text", None) and not getattr(part, "thought", False)
        ]
        rebuilt_text = GeminiPartResponse(
            text=text_all, thoughtSignature=signature or None
        )
        others = [
            part
            for part in kept
            if getattr(part, "inlineData", None) is not None
            or (getattr(part, "functionCall", None) is not None)
        ]
        thoughts = [
            part
            for part in kept
            if getattr(part, "thought", False) and getattr(part, "text", None)
        ]
        new_parts = [*thoughts, *others, rebuilt_text] if rebuilt else [rebuilt_text]
        new_candidates.append(
            candidate.model_copy(
                update={
                    "content": content.model_copy(update={"parts": new_parts}),
                    "finishReason": "STOP",
                }
            )
        )
    if not new_candidates:
        return resp
    return resp.model_copy(update={"candidates": new_candidates})


def _continue_tool_declaration(name: str) -> dict[str, object]:
    return {
        "name": name,
        "description": CONTINUE_TOOL_DESCRIPTION,
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "resume_hint": {
                    "type": "STRING",
                    "description": "可选：下一步准备继续写什么（一句话），便于保持上下文连贯。",
                }
            },
        },
    }


def inject_continue_tool(
    req: object, flags: EnhancementFlags
) -> tuple[object, str | None]:
    """在请求里注入「继续生成」工具声明，返回 (新请求, 生效的工具名)。

    以下情况不注入（自动退回 text 模式）：
    - 抗截断关闭、或模式不是 tool；
    - 客户端把 toolConfig 设成 NONE（模型被禁止调用工具）；
    - 已有同名声明（避免重复）。
    """
    if not flags.anti_truncation or flags.mode != "tool" or not flags.tool_name:
        return req, None
    tool_config = getattr(req, "toolConfig", None)
    if isinstance(tool_config, dict):
        calling = tool_config.get("functionCallingConfig")
        if (
            isinstance(calling, dict)
            and str(calling.get("mode") or "").upper() == "NONE"
        ):
            return req, None

    from aistudio_api.api.schemas import GeminiTool

    tools = list(getattr(req, "tools", None) or [])
    declaration = _continue_tool_declaration(flags.tool_name)
    for tool in tools:
        decls = getattr(tool, "functionDeclarations", None)
        if isinstance(decls, list) and any(
            isinstance(item, dict) and item.get("name") == flags.tool_name
            for item in decls
        ):
            return req, flags.tool_name

    merged = False
    for index, tool in enumerate(tools):
        decls = getattr(tool, "functionDeclarations", None)
        if isinstance(decls, list):
            tools[index] = tool.model_copy(
                update={"functionDeclarations": [*decls, declaration]}
            )
            merged = True
            break
    if not merged:
        tools = [*tools, GeminiTool(functionDeclarations=[declaration])]

    updates: dict[str, object] = {"tools": tools}
    if not isinstance(tool_config, dict):
        updates["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
    new_req = req.model_copy(update=updates)
    logger.debug("已注入继续生成工具: %s", flags.tool_name)
    return new_req, flags.tool_name


def inject_continue_instruction(req: object, flags: EnhancementFlags) -> object:
    """在 systemInstruction 末尾补一句「长回答请调用继续工具」的协作规则。"""
    if not flags.anti_truncation or flags.mode != "tool" or not flags.tool_name:
        return req
    from aistudio_api.api.schemas import GeminiContent, GeminiPart

    text = CONTINUE_TOOL_INSTRUCTION.format(tool=flags.tool_name)
    current = getattr(req, "systemInstruction", None)
    if current is None:
        content = GeminiContent(role="system", parts=[GeminiPart(text=text)])
    else:
        parts = [*list(getattr(current, "parts", []) or []), GeminiPart(text=text)]
        content = current.model_copy(update={"parts": parts})
    return req.model_copy(update={"systemInstruction": content})


def part_is_continue_call(part: object, tool_name: str | None) -> bool:
    if not tool_name:
        return False
    call = getattr(part, "functionCall", None)
    return bool(call is not None and str(getattr(call, "name", "")) == tool_name)


def response_parts(resp: object) -> list[object]:
    parts: list[object] = []
    for candidate in getattr(resp, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", []) or []:
            parts.append(part)
    return parts


def response_continue_called(resp: object, tool_name: str | None) -> bool:
    return any(part_is_continue_call(part, tool_name) for part in response_parts(resp))


def response_visible_text(resp: object) -> str:
    chunks: list[str] = []
    for part in response_parts(resp):
        text = getattr(part, "text", None)
        if text and not getattr(part, "thought", False):
            chunks.append(str(text))
    return "".join(chunks)


def response_continue_signature(resp: object, tool_name: str | None) -> str | None:
    """取出「继续生成」函数调用携带的 thoughtSignature。

    Gemini 要求回传历史里的 functionCall 必须带签名，否则直接 400：
    ``Function call is missing a thought_signature in functionCall parts``。
    所以合成续写回合时必须把模型自己那次调用留下的签名带上。
    """
    if not tool_name:
        return None
    for part in response_parts(resp):
        if part_is_continue_call(part, tool_name):
            signature = getattr(part, "thoughtSignature", None)
            if signature:
                return str(signature)
    return None


def build_continue_turns(
    text: str, tool_name: str, thought_signature: str | None = None
) -> tuple[object, object]:
    """构造「模型调用继续工具 + 网关回执」这一对历史轮次。

    ``thought_signature`` 必须来自模型自己那次 functionCall，否则上游 400。
    """
    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiFunctionCall,
        GeminiFunctionResponse,
        GeminiPart,
    )

    model_parts = []
    if text:
        model_parts.append(GeminiPart(text=text))
    model_parts.append(
        GeminiPart(
            functionCall=GeminiFunctionCall(name=tool_name, args={}),
            thoughtSignature=thought_signature,
        )
    )
    user_turn = GeminiContent(
        role="user",
        parts=[
            GeminiPart(
                functionResponse=GeminiFunctionResponse(
                    name=tool_name,
                    response={
                        "status": "continue",
                        "instruction": "请接着上文继续输出，不要重复已写内容。",
                    },
                )
            )
        ],
    )
    return GeminiContent(role="model", parts=model_parts), user_turn


def strip_continue_calls(resp: object, tool_name: str | None) -> object:
    """把内部「继续生成」工具调用从最终响应里摘掉，避免泄漏给客户端。"""
    if not tool_name:
        return resp
    changed = False
    new_candidates = []
    for candidate in getattr(resp, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        parts = list(getattr(content, "parts", []) or [])
        kept = [part for part in parts if not part_is_continue_call(part, tool_name)]
        if len(kept) != len(parts):
            changed = True
        new_candidates.append(
            candidate.model_copy(
                update={"content": content.model_copy(update={"parts": kept})}
            )
        )
    if not changed:
        return resp
    return resp.model_copy(update={"candidates": new_candidates})


# 非对话类模型（图片/语音/视频/音乐/研究类），列表里默认不展开也不列出
NON_CHAT_MODEL_MARKERS: tuple[str, ...] = (
    "image",
    "imagen",
    "tts",
    "transcribe",
    "veo",
    "lyria",
    "robotics",
    "deep-research",
    "antigravity",
    "nano-banana",
    "decision",
    "embedding",
    "learnlm",
)


def is_chat_model(model_id: str) -> bool:
    """判断是否为可对话的文本模型（用于决定是否进模型列表/展开变体）。"""
    lowered = (model_id or "").lower()
    if not lowered:
        return False
    if any(marker in lowered for marker in NON_CHAT_MODEL_MARKERS):
        return False
    return any(
        marker in lowered
        for marker in (
            "gemini",
            "gemma",
            "flash",
            "pro",
            "argon",
            "hydrogen",
            "carbon",
            "neon",
        )
    )


def build_model_variants(
    models: list[dict[str, object]],
    *,
    prefix_models: bool = True,
    include_base: bool = False,
    chat_only: bool = True,
    max_entries: int = 0,
) -> list[dict[str, object]]:
    """为每个基础模型生成「流式 / 假流式 / 抗截断」三个变体。

    - ``chat_only=True``：只列可对话的文本模型（图片/TTS/Veo/Lyria 等不进列表），
      避免客户端下拉框太长把后面的条目截断（SillyTavern 只显示约 60 条）。
    - ``include_base=False``：每个模型恰好三个变体，不额外列基础名。
    - ``max_entries>0``：兜底上限，超出部分截断并打日志。
    """

    def _clean(raw: object) -> str:
        return str(raw or "").removeprefix("models/")

    variants: list[dict[str, object]] = []
    for model in models:
        base_id = _clean(model.get("id") or model.get("name"))
        if not base_id:
            continue
        if chat_only and not is_chat_model(base_id):
            continue
        display = str(model.get("displayName") or base_id)
        if include_base:
            variants.append(dict(model))
        for suffix, label, desc in MODEL_VARIANTS:
            item = dict(model)
            full_id = f"{base_id}-{suffix}"
            item["id"] = f"models/{full_id}" if prefix_models else full_id
            if "name" in item:
                item["name"] = f"models/{full_id}"
            item["displayName"] = f"{display}（{label}）"
            item["description"] = f"{desc}｜基础模型 {base_id}"
            item["variant"] = suffix
            variants.append(item)

    if max_entries and len(variants) > max_entries:
        logger.warning(
            "模型列表超过上限，已截断: total=%d, cap=%d（可用 ?full=1 拉取完整列表）",
            len(variants),
            max_entries,
        )
        variants = variants[:max_entries]
    return variants


def split_model_flags(model_id: str | None) -> tuple[str, dict[str, bool], list[str]]:
    """剥离模型名后缀形式的增强开关，返回 (基础模型名, 开关覆盖, 命中说明)。"""
    raw = (model_id or "").strip()
    overrides: dict[str, bool] = {}
    hits: list[str] = []
    # 先匹配更长的后缀（-no-nt 必须优先于 -nt），否则会被截成 ...-no
    ordered = sorted(
        MODEL_SUFFIX_FLAGS.items(), key=lambda item: len(item[0]), reverse=True
    )
    changed = True
    while changed and raw:
        changed = False
        lowered = raw.lower()
        for suffix, flags in ordered:
            if lowered.endswith(suffix):
                raw = raw[: len(raw) - len(suffix)].rstrip("-")
                overrides.update(flags)
                hits.append(suffix)
                changed = True
                break
    return raw, overrides, hits


def resolve_flags(
    *,
    model_id: str | None = None,
    payload: dict[str, object] | None = None,
) -> EnhancementFlags:
    """合并「配置默认值 → 模型名后缀 → 请求体字段」得到最终开关。"""
    at_cfg, fs_cfg = _config_section()

    def _bool(value: object) -> bool | None:
        return value if isinstance(value, bool) else None

    def _int(value: object, fallback: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            return fallback
        return value

    base_model, suffix_overrides, suffix_hits = split_model_flags(model_id)

    flags = EnhancementFlags(
        anti_truncation=bool(at_cfg.get("enabled", True)),
        mode=str(at_cfg.get("mode") or "tool").strip().lower(),
        tool_name=str(at_cfg.get("tool_name") or "continue_generation").strip()
        or "continue_generation",
        max_rounds=_int(at_cfg.get("max_rounds"), 3),
        continue_prompt=str(at_cfg.get("continue_prompt") or DEFAULT_CONTINUE_PROMPT),
        drop_max_tokens=bool(at_cfg.get("ignore_client_max_tokens", True)),
        fake_stream=bool(fs_cfg.get("enabled", False)),
        chunk_chars=max(1, _int(fs_cfg.get("chunk_chars"), 24)),
        chunk_delay_ms=max(0, _int(fs_cfg.get("chunk_delay_ms"), 0)),
        model_hint=base_model,
    )
    if suffix_hits:
        flags.sources.append("suffix:" + ",".join(suffix_hits))
        if "anti_truncation" in suffix_overrides:
            flags.anti_truncation = bool(suffix_overrides["anti_truncation"])
        if "fake_stream" in suffix_overrides:
            flags.fake_stream = bool(suffix_overrides["fake_stream"])
        if "force_stream" in suffix_overrides:
            flags.force_stream = bool(suffix_overrides["force_stream"])

    if isinstance(payload, dict):
        for key, attr in (
            ("anti_truncation", "anti_truncation"),
            ("fake_stream", "fake_stream"),
        ):
            if key in payload:
                parsed = _bool(payload.get(key))
                if parsed is not None:
                    setattr(flags, attr, parsed)
                    flags.sources.append(f"request:{key}")
        if "anti_truncation_rounds" in payload:
            flags.max_rounds = max(
                0, _int(payload.get("anti_truncation_rounds"), flags.max_rounds)
            )
            flags.sources.append("request:anti_truncation_rounds")
        if "fake_stream_chunk_chars" in payload:
            flags.chunk_chars = max(
                1, _int(payload.get("fake_stream_chunk_chars"), flags.chunk_chars)
            )
            flags.sources.append("request:fake_stream_chunk_chars")

    return flags


def _sum_usage(
    usages: list[GeminiUsageMetadata | None],
) -> GeminiUsageMetadata:
    prompt = candidates = thoughts = total = 0
    cached: int | None = None
    for usage in usages:
        if usage is None:
            continue
        prompt += int(usage.promptTokenCount or 0)
        candidates += int(usage.candidatesTokenCount or 0)
        thoughts += int(usage.thoughtsTokenCount or 0)
        total += int(usage.totalTokenCount or 0)
        if usage.cachedContentTokenCount is not None:
            cached = int(usage.cachedContentTokenCount) + (cached or 0)
    if total == 0:
        total = prompt + candidates
    return GeminiUsageMetadata(
        promptTokenCount=prompt,
        candidatesTokenCount=candidates,
        thoughtsTokenCount=thoughts,
        totalTokenCount=total,
        cachedContentTokenCount=cached,
    )


def merge_responses(
    responses: list[GeminiGenerateContentResponse],
) -> GeminiGenerateContentResponse:
    """把多轮（被截断后续写）的响应合并成一份完整响应。"""
    if not responses:
        raise ValueError("merge_responses 需要至少一条响应")
    if len(responses) == 1:
        return responses[0]

    text_parts: list[str] = []
    thought_parts: list[str] = []
    images: list[GeminiPartResponse] = []
    function_calls: list[GeminiPartResponse] = []
    thought_sig = ""
    text_sig = ""

    for response in responses:
        for candidate in response.candidates:
            for part in candidate.content.parts:
                if part.text:
                    if part.thought:
                        thought_parts.append(part.text)
                        thought_sig = part.thoughtSignature or thought_sig
                    else:
                        text_parts.append(part.text)
                        text_sig = part.thoughtSignature or text_sig
                if part.inlineData is not None:
                    images.append(part)
                if part.functionCall is not None:
                    function_calls.append(part)

    merged_parts: list[GeminiPartResponse] = []
    if thought_parts:
        merged_parts.append(
            GeminiPartResponse(
                text="".join(thought_parts),
                thought=True,
                thoughtSignature=thought_sig or None,
            )
        )
    merged_parts.extend(images)
    text_all = "".join(text_parts)
    if text_all:
        merged_parts.append(
            GeminiPartResponse(text=text_all, thoughtSignature=text_sig or None)
        )
    merged_parts.extend(function_calls)
    if not merged_parts:
        merged_parts.append(GeminiPartResponse(text=""))

    last = responses[-1]
    last_candidate = last.candidates[0] if last.candidates else None
    return GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(parts=merged_parts),
                finishReason=last_candidate.finishReason if last_candidate else "STOP",
                index=0,
            )
        ],
        usageMetadata=_sum_usage([r.usageMetadata for r in responses]),
        modelVersion=last.modelVersion,
        responseId=last.responseId,
    )


def split_text_for_stream(text: str, chunk_chars: int) -> list[str]:
    """把完整文本切成适合 SSE 推送的小块（尽量不切坏代理对）。"""
    if not text:
        return []
    size = max(1, chunk_chars)
    chunks: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        end = min(length, index + size)
        # 避免把代理对（emoji）切成两半
        if 0 < end < length and 0xDC00 <= ord(text[end]) <= 0xDFFF:
            end += 1
        chunks.append(text[index:end])
        index = end
    return chunks


def sleep_seconds_for_chunk(flags: EnhancementFlags) -> float:
    return max(0.0, flags.chunk_delay_ms) / 1000.0


def now_seconds() -> float:
    return time.time()


__all__ = [
    "CONTINUE_TOOL_DESCRIPTION",
    "DEFAULT_CONTINUE_PROMPT",
    "OUTPUT_TOOL_DESCRIPTION",
    "EnhancementFlags",
    "apply_flags_to_request",
    "apply_output_tool_result",
    "args_to_text",
    "build_continue_turns",
    "build_model_variants",
    "inject_continue_instruction",
    "inject_continue_tool",
    "inject_output_instruction",
    "inject_output_tool",
    "merge_responses",
    "now_seconds",
    "part_is_continue_call",
    "resolve_flags",
    "response_continue_called",
    "response_continue_signature",
    "response_output_text",
    "response_visible_text",
    "sleep_seconds_for_chunk",
    "split_model_flags",
    "split_text_for_stream",
    "strip_continue_calls",
]
