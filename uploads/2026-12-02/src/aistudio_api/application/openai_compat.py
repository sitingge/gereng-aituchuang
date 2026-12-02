"""OpenAI Chat Completions 协议适配层。

把 OpenAI 风格的 ``/v1/chat/completions`` 请求翻译成内部 Gemini 流水线请求，
再把 Gemini 的响应/SSE 事件翻译回 OpenAI 响应体与 ``chat.completion.chunk`` 流。

设计原则：
1. 只做协议翻译，不重复实现账号轮换与重试（全部复用 api_service_gemini）；
2. 上游错误保持真实语义：429=该账号该模型额度耗尽已切号、403/5xx=网络类故障；
3. 对未知的 OpenAI 参数保持宽容（忽略而不是 400），提升第三方客户端兼容性。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiFunctionCall,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiInlineData,
    GeminiPart,
    GeminiTool,
)
from aistudio_api.config import DEFAULT_TEXT_MODEL
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("openai.compat")

# 明确属于 Google 家族的模型标识片段：命中则原样透传给上游
GOOGLE_MODEL_HINTS: tuple[str, ...] = (
    "gemini",
    "gemma",
    "veo",
    "imagen",
    "hydrogen",
    "argon",
    "carbon",
    "learnlm",
    "deep-research",
    "omni",
    "nano-banana",
    "maas",
)

GEMINI_TO_OPENAI_FINISH_REASON: dict[str, str] = {
    "STOP": "stop",
    "FINISH_REASON_UNSPECIFIED": "stop",
    "MAX_TOKENS": "length",
    # 上游安全拦截不向客户端暴露成 content_filter：OpenAI 协议客户端（含 Codex/DSH 这类
    # 代理壳）会把 content_filter 当成硬失败直接中断整轮对话，而网关随后已经用
    # 「非流式补偿重试 + 兜底提示」把内容补上，所以统一回落成 stop。
    "SAFETY": "stop",
    "RECITATION": "stop",
    "BLOCKLIST": "stop",
    "PROHIBITED_CONTENT": "stop",
    "SPII": "stop",
    "IMAGE_SAFETY": "stop",
    "IMAGE_PROHIBITED_CONTENT": "stop",
    "IMAGE_RECITATION": "stop",
    "LANGUAGE": "stop",
    "OTHER": "stop",
    "MALFORMED_FUNCTION_CALL": "stop",
    "UNEXPECTED_TOOL_CALL": "stop",
    "TOO_MANY_TOOL_CALLS": "stop",
    "NO_IMAGE": "stop",
    "MISSING_THOUGHT_SIGNATURE": "stop",
}

OPENAI_STATUS_TO_ERROR_TYPE: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
    500: "server_error",
    502: "api_error",
    503: "service_unavailable",
    504: "timeout_error",
}


def resolve_model_id(raw_model: str | None) -> str:
    """把客户端传入的模型名解析为候选的上游模型 ID。

    - 形如 ``models/gemini-x`` 去掉 ``models/`` 前缀；
    - 命中 ``model_aliases.mapping``（如 ``gpt-4o`` → ``gemini-3.8-flash``）直接替换；
    - Google 家族模型原样保留，交给上游列表校验；
    - 其余未知名称回落到 ``model_aliases.fallback``（默认 ``gemini-flash-latest``）。
    """
    raw = (raw_model or "").strip()
    if raw.startswith("models/"):
        raw = raw.removeprefix("models/")
    if not raw:
        return DEFAULT_TEXT_MODEL
    lowered = raw.lower()

    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_model_aliases,
        )

        alias_cfg = get_configured_model_aliases()
    except Exception:
        alias_cfg = {}
    mapping = alias_cfg.get("mapping") if isinstance(alias_cfg, dict) else None
    if isinstance(mapping, dict):
        for key, value in mapping.items():
            if str(key).removeprefix("models/").lower() == lowered:
                target = str(value).removeprefix("models/")
                logger.info("模型名别名替换: %s -> %s", raw, target)
                return target

    if any(hint in lowered for hint in GOOGLE_MODEL_HINTS):
        return raw

    fallback = ""
    if isinstance(alias_cfg, dict):
        fallback = str(alias_cfg.get("fallback") or "").strip()
    fallback = fallback or DEFAULT_TEXT_MODEL
    logger.info("模型名不在已知范围，回退: %s -> %s", raw, fallback)
    return fallback


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _parse_data_url(url: str) -> tuple[str, str] | None:
    """解析 ``data:image/png;base64,xxx`` → (mime, base64)。"""
    if not url.startswith("data:"):
        return None
    header, _, payload = url.partition(",")
    if not payload:
        return None
    mime = header.removeprefix("data:").split(";", 1)[0] or "image/png"
    return mime, payload


def _content_parts_from_openai(content: Any) -> list[GeminiPart]:
    """把 OpenAI 的 content（字符串或多模态数组）转换为 Gemini Part 列表。"""
    parts: list[GeminiPart] = []
    if isinstance(content, str):
        if content:
            parts.append(GeminiPart(text=content))
        return parts
    for item in _as_list(content):
        if isinstance(item, str):
            if item:
                parts.append(GeminiPart(text=item))
            continue
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type in ("text", "input_text"):
            text = item.get("text")
            if isinstance(text, str) and text:
                parts.append(GeminiPart(text=text))
        elif item_type in ("image_url", "input_image"):
            raw = item.get("image_url")
            url = ""
            if isinstance(raw, dict):
                url = str(raw.get("url") or "")
            elif isinstance(raw, str):
                url = raw
            if not url:
                url = str(item.get("url") or "")
            if not url:
                continue
            parsed = _parse_data_url(url)
            if parsed is not None:
                mime, b64 = parsed
                parts.append(
                    GeminiPart(inlineData=GeminiInlineData(mimeType=mime, data=b64))
                )
            else:
                from aistudio_api.api.schemas import GeminiFileData

                parts.append(GeminiPart(fileData=GeminiFileData(fileUri=url)))
    return parts


def _tool_call_name_map(messages: list[dict[str, Any]]) -> dict[str, str]:
    """收集 tool_call_id → function name 映射，供 tool 结果消息回填函数名。"""
    mapping: dict[str, str] = {}
    for msg in messages:
        for call in _as_list(msg.get("tool_calls")):
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            func = (
                call.get("function") if isinstance(call.get("function"), dict) else {}
            )
            name = str(func.get("name") or (call.get("name") or ""))
            if call_id and name:
                mapping[call_id] = name
    return mapping


def _convert_tools(
    payload: dict[str, Any],
) -> tuple[list[GeminiTool] | None, dict[str, Any] | None]:
    """OpenAI tools / tool_choice → Gemini tools / toolConfig。"""
    declarations: list[dict[str, Any]] = []
    for tool in _as_list(payload.get("tools")):
        if not isinstance(tool, dict):
            continue
        func = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(func.get("name") or "")
        if not name:
            continue
        decl: dict[str, Any] = {"name": name}
        desc = func.get("description")
        if isinstance(desc, str) and desc:
            decl["description"] = desc
        params = func.get("parameters")
        if isinstance(params, dict) and params:
            decl["parameters"] = params
        declarations.append(decl)

    # legacy functions 字段
    for func in _as_list(payload.get("functions")):
        if not isinstance(func, dict):
            continue
        name = str(func.get("name") or "")
        if not name:
            continue
        decl = {"name": name}
        if isinstance(func.get("description"), str):
            decl["description"] = func["description"]
        if isinstance(func.get("parameters"), dict):
            decl["parameters"] = func["parameters"]
        declarations.append(decl)

    tools: list[GeminiTool] | None = (
        [GeminiTool(functionDeclarations=declarations)] if declarations else None
    )

    tool_config: dict[str, Any] | None = None
    choice = payload.get("tool_choice")
    if tools is not None and choice is not None:
        if isinstance(choice, str):
            mode = {
                "auto": "AUTO",
                "none": "NONE",
                "required": "ANY",
                "any": "ANY",
            }.get(choice.strip().lower())
            if mode:
                tool_config = {"functionCallingConfig": {"mode": mode}}
        elif isinstance(choice, dict):
            func = (
                choice.get("function")
                if isinstance(choice.get("function"), dict)
                else {}
            )
            name = str(func.get("name") or "")
            if name:
                tool_config = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [name],
                    }
                }
    return tools, tool_config


def _convert_response_format(payload: dict[str, Any]) -> dict[str, Any]:
    """OpenAI response_format → Gemini responseMimeType / responseSchema。"""
    fmt = payload.get("response_format")
    if isinstance(fmt, str):
        if fmt.strip().lower() == "json_object":
            return {"responseMimeType": "application/json"}
        return {}
    if not isinstance(fmt, dict):
        return {}
    fmt_type = str(fmt.get("type") or "").strip().lower()
    if fmt_type == "json_object":
        return {"responseMimeType": "application/json"}
    if fmt_type == "json_schema":
        schema_obj = (
            fmt.get("json_schema") if isinstance(fmt.get("json_schema"), dict) else {}
        )
        schema = schema_obj.get("schema")
        result: dict[str, Any] = {"responseMimeType": "application/json"}
        if isinstance(schema, dict) and schema:
            result["responseSchema"] = schema
        return result
    return {}


def openai_request_to_gemini(
    payload: dict[str, Any], model_id: str
) -> GeminiGenerateContentRequest:
    """把 OpenAI Chat Completions 请求翻译为 Gemini generateContent 请求。"""
    logger.debug(
        "OpenAI→Gemini 转换: 请求模型=%s, 解析模型=%s",
        payload.get("model"),
        model_id,
    )
    messages = [m for m in _as_list(payload.get("messages")) if isinstance(m, dict)]
    call_names = _tool_call_name_map(messages)

    system_parts: list[GeminiPart] = []
    contents: list[GeminiContent] = []

    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        if role in ("system", "developer"):
            system_parts.extend(_content_parts_from_openai(msg.get("content")))
            continue

        if role in ("tool", "function"):
            call_id = str(msg.get("tool_call_id") or msg.get("id") or "")
            name = str(msg.get("name") or call_names.get(call_id) or "tool")
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                text = raw_content
            else:
                text = json.dumps(raw_content, ensure_ascii=False)
            try:
                parsed: Any = (
                    json.loads(text) if text.strip().startswith(("{", "[")) else text
                )
            except Exception:
                parsed = text
            from aistudio_api.api.schemas import GeminiFunctionResponse

            fr = GeminiFunctionResponse(
                name=name,
                response=parsed if isinstance(parsed, dict) else {"result": parsed},
                id=call_id or None,
            )
            contents.append(
                GeminiContent(role="user", parts=[GeminiPart(functionResponse=fr)])
            )
            continue

        parts = _content_parts_from_openai(msg.get("content"))
        for call in _as_list(msg.get("tool_calls")):
            if not isinstance(call, dict):
                continue
            func = (
                call.get("function") if isinstance(call.get("function"), dict) else {}
            )
            name = str(func.get("name") or call.get("name") or "unknown")
            raw_args = func.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args: Any = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    args = {"raw": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            parts.append(
                GeminiPart(
                    functionCall=GeminiFunctionCall(
                        name=name,
                        args=args,
                        id=str(call.get("id") or "") or None,
                    )
                )
            )

        gemini_role = "model" if role == "assistant" else "user"
        if not parts:
            continue
        contents.append(GeminiContent(role=gemini_role, parts=parts))

    if not contents:
        raise ValueError("messages 不能为空，至少需要一条 user 消息")

    # 合并连续的相同角色轮次，兼容部分客户端把 assistant 拆成多条消息的写法
    merged: list[GeminiContent] = []
    for content in contents:
        if merged and merged[-1].role == content.role:
            merged[-1].parts.extend(content.parts)
        else:
            merged.append(content)

    generation: dict[str, Any] = {}
    if isinstance(payload.get("temperature"), (int, float)):
        generation["temperature"] = float(payload["temperature"])
    if isinstance(payload.get("top_p"), (int, float)):
        generation["topP"] = float(payload["top_p"])
    max_tokens = payload.get("max_completion_tokens")
    if not isinstance(max_tokens, int):
        max_tokens = payload.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        generation["maxOutputTokens"] = max_tokens
    if isinstance(payload.get("top_k"), int):
        generation["topK"] = int(payload["top_k"])
    if isinstance(payload.get("seed"), int):
        generation["seed"] = int(payload["seed"])
    if isinstance(payload.get("presence_penalty"), (int, float)):
        generation["presencePenalty"] = float(payload["presence_penalty"])
    if isinstance(payload.get("frequency_penalty"), (int, float)):
        generation["frequencyPenalty"] = float(payload["frequency_penalty"])

    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        generation["stopSequences"] = [stop]
    elif isinstance(stop, list):
        stops = [str(s) for s in stop if isinstance(s, (str, int, float)) and str(s)]
        if stops:
            generation["stopSequences"] = stops

    generation.update(_convert_response_format(payload))

    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        generation["reasoningEffort"] = effort.strip().lower()

    tools, tool_config = _convert_tools(payload)

    return GeminiGenerateContentRequest(
        contents=merged,
        systemInstruction=(GeminiContent(parts=system_parts) if system_parts else None),
        tools=tools,
        toolConfig=tool_config,
        generationConfig=GeminiGenerationConfig(**generation) if generation else None,
    )


def _usage_to_openai(
    usage: dict[str, Any] | None, *, include_reasoning: bool = True
) -> dict[str, Any] | None:
    if not usage:
        return None
    prompt_tokens = int(
        usage.get("promptTokenCount") or usage.get("prompt_tokens") or 0
    )
    completion_tokens = int(
        usage.get("candidatesTokenCount") or usage.get("completion_tokens") or 0
    )
    reasoning_tokens = int(
        usage.get("thoughtsTokenCount") or usage.get("reasoning_tokens") or 0
    )
    total_tokens = int(usage.get("totalTokenCount") or usage.get("total_tokens") or 0)
    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens
    cached = usage.get("cachedContentTokenCount") or usage.get("cached_tokens")
    payload: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    if include_reasoning and reasoning_tokens:
        payload["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    if isinstance(cached, int) and not isinstance(cached, bool):
        payload["prompt_tokens_details"] = {"cached_tokens": cached}
    return payload


def gemini_response_to_openai(
    resp: GeminiGenerateContentResponse,
    *,
    requested_model: str,
    include_usage: bool = True,
) -> dict[str, Any]:
    """把 Gemini 非流式响应翻译为 OpenAI ``chat.completion``。"""
    text_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []

    candidate = resp.candidates[0] if resp.candidates else None
    for part in candidate.content.parts if candidate is not None else []:
        if part.text:
            if getattr(part, "thought", False):
                reasoning_chunks.append(part.text)
            else:
                text_chunks.append(part.text)
        if part.functionCall is not None:
            args = part.functionCall.args
            if args is None:
                args = {}
            arguments = (
                args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            )
            tool_calls.append(
                {
                    "id": part.functionCall.id or f"call_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": part.functionCall.name,
                        "arguments": arguments,
                    },
                }
            )
        if part.inlineData is not None:
            images.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{part.inlineData.mimeType};base64,{part.inlineData.data}"
                    },
                }
            )

    finish_raw = (candidate.finishReason or "STOP") if candidate is not None else "STOP"
    finish_reason = GEMINI_TO_OPENAI_FINISH_REASON.get(str(finish_raw).upper(), "stop")
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"

    content = "".join(text_chunks)
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content if content or not tool_calls else None,
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    if reasoning_chunks:
        message["reasoning_content"] = "".join(reasoning_chunks)
    if images and not content:
        message["content"] = images

    return {
        "id": f"chatcmpl-{resp.responseId or uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ],
        "usage": _usage_to_openai(
            resp.usageMetadata.model_dump(mode="json")
            if resp.usageMetadata is not None
            else None
        )
        if include_usage
        else None,
    }


def make_chunk(
    *,
    chunk_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


def gemini_sse_event_to_openai_deltas(
    event: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """把单条 Gemini SSE 事件翻译为 (delta, finish_reason)。"""
    delta: dict[str, Any] = {}
    finish_reason: str | None = None
    candidates = event.get("candidates")
    if isinstance(candidates, list) and candidates:
        candidate = candidates[0] if isinstance(candidates[0], dict) else {}
        content = (
            candidate.get("content")
            if isinstance(candidate.get("content"), dict)
            else {}
        )
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        text_parts: list[str] = []
        thought_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                if part.get("thought"):
                    thought_parts.append(text)
                else:
                    text_parts.append(text)
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                args = fc.get("args")
                arguments = (
                    args
                    if isinstance(args, str)
                    else json.dumps(args or {}, ensure_ascii=False)
                )
                tool_calls.append(
                    {
                        "index": len(tool_calls),
                        "id": str(fc.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                        "type": "function",
                        "function": {"name": str(fc["name"]), "arguments": arguments},
                    }
                )
        if text_parts:
            delta["content"] = "".join(text_parts)
        if thought_parts:
            delta["reasoning_content"] = "".join(thought_parts)
        if tool_calls:
            delta["tool_calls"] = tool_calls
        raw_finish = candidate.get("finishReason")
        if isinstance(raw_finish, str) and raw_finish:
            finish_reason = GEMINI_TO_OPENAI_FINISH_REASON.get(
                raw_finish.upper(), "stop"
            )
            if tool_calls and finish_reason == "stop":
                finish_reason = "tool_calls"
    return delta, finish_reason


def openai_error_payload(exc: Exception) -> tuple[int, dict[str, Any]]:
    """把内部异常翻译为 OpenAI 风格错误体 (status_code, body)。"""
    from fastapi import HTTPException

    from aistudio_api.application.api_service_gemini import (
        classify_gemini_error_payload,
    )

    message = ""
    status_code = 500
    detail: Any = None
    if isinstance(exc, HTTPException):
        status_code = int(exc.status_code)
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or detail)
        elif detail is not None:
            message = str(detail)
    else:
        status_code, message, _ = classify_gemini_error_payload(exc)

    if status_code < 400:
        status_code = 500
    error_type = OPENAI_STATUS_TO_ERROR_TYPE.get(status_code, "api_error")
    code: Any = status_code
    if isinstance(detail, dict) and detail.get("type"):
        code = str(detail["type"])
    return status_code, {
        "error": {
            "message": message or "upstream error",
            "type": error_type,
            "param": None,
            "code": code,
        }
    }
