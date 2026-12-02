"""OpenAI 兼容路由：/v1/chat/completions、/v1/models、/v1/images/generations。

与 /v1beta 的 Google 原生协议并存，两条协议共用同一个账号池与调度器：
Google 原生：  POST /v1beta/models/{model}:generateContent
OpenAI 兼容： POST /v1/chat/completions
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aistudio_api.api.dependencies import get_client, get_runtime_state
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
)
from aistudio_api.application.enhancements import (
    EnhancementFlags,
    resolve_flags,
    sleep_seconds_for_chunk,
    split_text_for_stream,
)
from aistudio_api.application.openai_compat import (
    gemini_response_to_openai,
    gemini_sse_event_to_openai_deltas,
    make_chunk,
    openai_error_payload,
    openai_request_to_gemini,
    resolve_model_id,
)
from aistudio_api.config import DEFAULT_TEXT_MODEL
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.openai")

router = APIRouter()
# 模型列表对客户端公开（很多客户端在配 Key 前先探测模型）
public_router = APIRouter()

DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-image"


def _error_response(
    status_code: int,
    message: str,
    error_type: str = "invalid_request_error",
    *,
    request: Request | None = None,
    detail: Any = None,
) -> JSONResponse:
    """统一 OpenAI 错误体，并把整条错误写进控制台的「报错记录」。"""
    from aistudio_api.infrastructure.utils.error_log import record_error

    record = record_error(
        path=request.url.path if request is not None else "/v1",
        method=request.method if request is not None else "POST",
        status=status_code,
        message=message,
        code=error_type,
        detail=detail,
        source="openai",
    )
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": status_code,
                "error_id": record["id"],
            }
        },
    )


def _error_from_exc(
    exc: Exception, request: Request | None = None
) -> JSONResponse:
    """把内部异常翻译成 OpenAI 错误体，同时完整留档（含堆栈）。"""
    from aistudio_api.infrastructure.utils.error_log import record_error

    status, body = openai_error_payload(exc)
    err = body.get("error") if isinstance(body, dict) else {}
    err_dict = err if isinstance(err, dict) else {}
    record = record_error(
        path=request.url.path if request is not None else "/v1",
        method=request.method if request is not None else "POST",
        status=status,
        message=str(err_dict.get("message") or exc),
        code=str(err_dict.get("type") or "api_error"),
        exc=exc,
        upstream_body=str(exc),
        source="openai",
    )
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body["error"]["error_id"] = record["id"]
    return JSONResponse(status_code=status, content=body)


def _iter_sse_payloads(raw_text: str) -> list[str]:
    payloads: list[str] = []
    for block in raw_text.split("\n\n"):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    payloads.append(data)
    return payloads


def _wants_usage(payload: dict[str, Any]) -> bool:
    opts = payload.get("stream_options")
    if isinstance(opts, dict):
        return bool(opts.get("include_usage", True))
    return True


async def _sse_json(
    response: StreamingResponse,
) -> AsyncGenerator[dict[str, Any], None]:
    iterator = response.body_iterator
    buffer = ""
    async with aclosing(iterator):  # type: ignore[arg-type]
        async for raw in iterator:
            text = (
                raw.decode("utf-8", errors="replace")
                if isinstance(raw, bytes)
                else str(raw)
            )
            buffer += text
            while "\n\n" in buffer:
                frame, buffer = buffer.split("\n\n", 1)
                for data in _iter_sse_payloads(frame):
                    if data == "[DONE]":
                        continue
                    try:
                        event = json.loads(data)
                    except Exception:
                        continue
                    if isinstance(event, dict):
                        yield event


EMPTY_FALLBACK_TEXT = (
    "（上游这次没有返回内容：常见于模型侧安全拦截或空候选。"
    "网关已自动重试；若仍为空请直接重发，或改用 -假流式 变体/其他模型。）"
)

_EMPTY_RECOVERY_ROUNDS = 2


def _build_stream_response(
    *,
    gemini_response: StreamingResponse,
    requested_model: str,
    include_usage: bool,
    path: str = "/v1/chat/completions",
    recover_empty: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
) -> StreamingResponse:
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    async def event_stream() -> AsyncGenerator[str, None]:
        finish_reason: str | None = None
        role_sent = False
        last_usage: dict[str, Any] | None = None
        recovered_usage: dict[str, Any] | None = None
        visible_chunks = 0

        async def emit(delta: dict[str, Any]) -> AsyncGenerator[str, None]:
            nonlocal role_sent, visible_chunks
            if not delta:
                return
            if delta.get("content") or delta.get("tool_calls"):
                visible_chunks += 1
            if not role_sent:
                delta = {"role": "assistant", **delta}
                role_sent = True
            yield (
                "data: "
                + json.dumps(
                    make_chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta=delta,
                    ),
                    ensure_ascii=False,
                )
                + "\n\n"
            )

        stream_failure: Exception | None = None
        try:
            async for event in _sse_json(gemini_response):
                if "error" in event:
                    err = (
                        event.get("error")
                        if isinstance(event.get("error"), dict)
                        else {}
                    )
                    # 一个字都还没吐给客户端时，这个错误可以靠非流式补偿救回来，
                    # 不要直接把错误帧推给客户端（客户端会整轮失败）。
                    stream_failure = RuntimeError(
                        str(err.get("message") or "upstream error")
                    )
                    break

                usage = event.get("usageMetadata")
                if isinstance(usage, dict):
                    last_usage = usage

                delta, fr = gemini_sse_event_to_openai_deltas(event)
                if fr:
                    finish_reason = fr
                if delta:
                    async for chunk in emit(delta):
                        yield chunk
        except Exception as exc:  # 流中断保留异常，稍后决定是重试还是报错
            stream_failure = exc

        if stream_failure is not None and visible_chunks:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常: %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="stream_error",
                exc=stream_failure,
                source="openai_stream",
            )
            _status, body = openai_error_payload(stream_failure)
            body["error"]["error_id"] = _err["id"]
            yield "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
            return

        # 上游 0 正文（安全拦截 / 空候选 / 首包即错误）时，先改用非流式重试拿真实内容。
        if visible_chunks == 0 and recover_empty is not None:
            logger.warning(
                "上游流式返回空内容(finish=%s, error=%s)，切换非流式补偿重试",
                finish_reason,
                stream_failure,
            )
            recovered = await recover_empty()
            if recovered:
                delta: dict[str, Any] = {}
                text = recovered.get("text")
                if isinstance(text, str) and text:
                    delta["content"] = text
                tool_calls = recovered.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    delta["tool_calls"] = tool_calls
                if delta:
                    async for chunk in emit(delta):
                        yield chunk
                usage_payload = recovered.get("usage")
                if isinstance(usage_payload, dict):
                    recovered_usage = usage_payload
                finish_reason = "stop"

        if visible_chunks == 0 and stream_failure is not None:
            # 补偿也没救回来：把真实错误推给客户端，方便定位（空候选不算错误）。
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("OpenAI 流式转发异常(补偿失败): %s", stream_failure)
            status = openai_error_payload(stream_failure)[0]
            _err = record_error(
                path=path,
                method="POST",
                status=status,
                message=str(stream_failure),
                code="stream_error",
                exc=stream_failure,
                source="openai_stream",
            )
            _status, body = openai_error_payload(stream_failure)
            body["error"]["error_id"] = _err["id"]
            yield "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
            return

        if visible_chunks == 0:
            # 兜底：宁可给一句可读提示，也不要让客户端收到「流结束但零内容」。
            logger.warning("上游多次空响应，返回兜底提示文本: model=%s", requested_model)
            async for chunk in emit({"content": EMPTY_FALLBACK_TEXT}):
                yield chunk

        final_finish = finish_reason or "stop"
        if final_finish not in ("stop", "length", "tool_calls"):
            final_finish = "stop"
        yield (
            "data: "
            + json.dumps(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason=final_finish,
                ),
                ensure_ascii=False,
            )
            + "\n\n"
        )
        if include_usage and recovered_usage is not None:
            yield (
                "data: "
                + json.dumps(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": recovered_usage,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            yield "data: [DONE]\n\n"
            return
        if include_usage:
            from aistudio_api.application.openai_compat import _usage_to_openai

            usage_payload = _usage_to_openai(last_usage) or {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            }
            yield (
                "data: "
                + json.dumps(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": usage_payload,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _fake_stream_response(
    *,
    client: AIStudioClient,
    gemini_req: GeminiGenerateContentRequest,
    model_id: str,
    requested_model: str,
    flags: EnhancementFlags,
    include_usage: bool,
    request: Request | None = None,
) -> Any:
    """假流式：非流式拿完整结果（含抗截断续写），再按块以 SSE 推给客户端。"""
    from aistudio_api.application.api_service_gemini import generate_with_continuation

    started = time.perf_counter()
    try:
        resp = await generate_with_continuation(model_id, gemini_req, client, flags)
        content = gemini_response_to_openai(resp, requested_model=requested_model)
    except Exception as exc:
        return _error_from_exc(exc, request)

    choice = content["choices"][0]
    message = choice["message"]
    usage = content.get("usage")
    finish_reason = choice.get("finish_reason") or "stop"
    raw_content = message.get("content")
    text = raw_content if isinstance(raw_content, str) else ""
    reasoning = message.get("reasoning_content")
    tool_calls = message.get("tool_calls")
    if not text and not tool_calls:
        # 假流式同样是「一次非流式取全量」，空内容会让客户端判定整轮失败。
        logger.warning("假流式上游空响应，返回兜底提示: model=%s", requested_model)
        text = EMPTY_FALLBACK_TEXT
        finish_reason = "stop"
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    delay = sleep_seconds_for_chunk(flags)
    pieces = split_text_for_stream(text, flags.chunk_chars)
    logger.info(
        "假流式响应: model=%s, 字符=%d, 切片=%d, 用时=%.1fms",
        requested_model,
        len(text),
        len(pieces),
        (time.perf_counter() - started) * 1000,
    )

    async def event_stream() -> AsyncGenerator[str, None]:
        yield _sse(
            make_chunk(
                chunk_id=chunk_id,
                created=created,
                model=requested_model,
                delta={"role": "assistant"},
            )
        )
        if isinstance(reasoning, str) and reasoning:
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={"reasoning_content": reasoning},
                )
            )
        for piece in pieces:
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={"content": piece},
                )
            )
            if delay > 0:
                await asyncio.sleep(delay)
        if isinstance(tool_calls, list) and tool_calls:
            indexed = [
                {"index": index, **call} for index, call in enumerate(tool_calls)
            ]
            yield _sse(
                make_chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={"tool_calls": indexed},
                )
            )
        yield _sse(
            make_chunk(
                chunk_id=chunk_id,
                created=created,
                model=requested_model,
                delta={},
                finish_reason=finish_reason,
            )
        )
        if include_usage:
            yield _sse(
                {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [],
                    "usage": usage
                    or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI Chat Completions（支持 stream / tools / json_schema）。"""
    from aistudio_api.application.api_service_gemini import (
        generate_with_continuation,
        handle_gemini_generate_content,
    )
    from aistudio_api.infrastructure.utils import activity_log

    activity_log.set_protocol("openai")

    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    requested_model = str(payload.get("model") or DEFAULT_TEXT_MODEL)
    flags = resolve_flags(model_id=requested_model, payload=payload)
    stream = bool(payload.get("stream"))
    include_usage = _wants_usage(payload)

    try:
        model_id = resolve_model_id(flags.model_hint or requested_model)
        gemini_req = openai_request_to_gemini(payload, model_id)
    except ValueError as exc:
        return _error_response(400, str(exc), request=request)
    except Exception as exc:
        return _error_from_exc(exc, request)

    logger.info(
        "OpenAI 请求: model=%s -> %s, stream=%s, fake_stream=%s, anti_trunc=%s, messages=%d",
        requested_model,
        model_id,
        stream,
        flags.fake_stream,
        flags.anti_truncation,
        len(gemini_req.contents),
    )

    # 空响应补偿：上游可能因安全拦截/空候选返回零正文，此时改用非流式再要一遍，
    # 拿到真实内容就补发给客户端；全部失败才用兜底提示，避免客户端收到空回复。
    async def _recover_empty() -> dict[str, Any] | None:
        for round_index in range(_EMPTY_RECOVERY_ROUNDS):
            try:
                retry_resp = await generate_with_continuation(
                    model_id, gemini_req, client, flags
                )
            except Exception as exc:  # 重试本身失败就继续下一轮
                logger.warning(
                    "空响应补偿重试失败(%d/%d): %s",
                    round_index + 1,
                    _EMPTY_RECOVERY_ROUNDS,
                    exc,
                )
                continue
            chat = gemini_response_to_openai(
                retry_resp, requested_model=requested_model
            )
            message = chat["choices"][0]["message"]
            text = message.get("content")
            tool_calls = message.get("tool_calls")
            if (isinstance(text, str) and text) or (
                isinstance(tool_calls, list) and tool_calls
            ):
                logger.info(
                    "空响应补偿成功(%d/%d): 字符=%d, tool_calls=%d",
                    round_index + 1,
                    _EMPTY_RECOVERY_ROUNDS,
                    len(text) if isinstance(text, str) else 0,
                    len(tool_calls) if isinstance(tool_calls, list) else 0,
                )
                return {
                    "text": text if isinstance(text, str) else "",
                    "tool_calls": tool_calls,
                    "usage": chat.get("usage"),
                }
        return None

    # 假流式：客户端要 stream，但上游用非流式拿完整结果再由网关切片推送
    if stream and flags.fake_stream:
        return await _fake_stream_response(
            client=client,
            gemini_req=gemini_req,
            model_id=model_id,
            requested_model=requested_model,
            flags=flags,
            include_usage=include_usage,
        )

    if stream:
        try:
            gemini_response = await handle_gemini_generate_content(
                model_id, gemini_req, client, stream=True, flags=flags
            )
        except Exception as exc:
            return _error_from_exc(exc, request)
        return _build_stream_response(
            gemini_response=gemini_response,
            requested_model=requested_model,
            include_usage=include_usage,
            path=request.url.path,
            recover_empty=_recover_empty,
        )

    try:
        resp = await generate_with_continuation(model_id, gemini_req, client, flags)
        content = gemini_response_to_openai(resp, requested_model=requested_model)
    except Exception as exc:
        return _error_from_exc(exc, request)

    choice = content["choices"][0]
    message = choice["message"]
    text = message.get("content")
    tool_calls = message.get("tool_calls")
    if not (isinstance(text, str) and text) and not tool_calls:
        recovered = await _recover_empty()
        if recovered:
            content = {
                **content,
                "choices": [
                    {
                        **choice,
                        "message": {
                            "role": "assistant",
                            "content": recovered["text"]
                            if recovered["text"]
                            else None,
                            **(
                                {"tool_calls": recovered["tool_calls"]}
                                if recovered.get("tool_calls")
                                else {}
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": recovered.get("usage") or content.get("usage"),
            }
        else:
            logger.warning("上游非流式空响应，返回兜底提示: model=%s", requested_model)
            content = {
                **content,
                "choices": [
                    {
                        **choice,
                        "message": {
                            "role": "assistant",
                            "content": EMPTY_FALLBACK_TEXT,
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
    return JSONResponse(content=content)


@router.post("/v1/completions")
async def legacy_completions(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI legacy /v1/completions：prompt 直接包装成单轮对话。"""
    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    prompt = payload.get("prompt")
    if isinstance(prompt, list):
        prompt = "\n".join(str(p) for p in prompt if p is not None)
    if not isinstance(prompt, str) or not prompt:
        return _error_response(400, "prompt 不能为空", request=request)

    requested_model = str(payload.get("model") or DEFAULT_TEXT_MODEL)
    flags = resolve_flags(model_id=requested_model, payload=payload)
    model_id = resolve_model_id(flags.model_hint or requested_model)
    chat_payload: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": payload.get("temperature"),
        "top_p": payload.get("top_p"),
        "max_tokens": payload.get("max_tokens"),
        "stop": payload.get("stop"),
        "seed": payload.get("seed"),
    }
    try:
        from aistudio_api.application.api_service_gemini import (
            generate_with_continuation,
        )

        gemini_req = openai_request_to_gemini(chat_payload, model_id)
        resp = await generate_with_continuation(model_id, gemini_req, client, flags)
    except Exception as exc:
        return _error_from_exc(exc, request)

    chat = gemini_response_to_openai(resp, requested_model=requested_model)
    choice = chat["choices"][0]
    message = choice["message"]
    text = message.get("content") if isinstance(message.get("content"), str) else ""
    return JSONResponse(
        content={
            "id": chat["id"].replace("chatcmpl", "cmpl"),
            "object": "text_completion",
            "created": chat["created"],
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "text": text or "",
                    "finish_reason": choice["finish_reason"],
                    "logprobs": None,
                }
            ],
            "usage": chat.get("usage"),
        }
    )


@router.post("/v1/images/generations")
async def images_generations(
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    """OpenAI 图片生成：复用 Gemini 原生图片模型，返回 b64_json。"""
    from aistudio_api.application.api_service_gemini import _do_generate_content

    try:
        payload: Any = await request.json()
    except Exception:
        return _error_response(400, "请求体必须是合法 JSON", request=request)
    if not isinstance(payload, dict):
        return _error_response(400, "请求体必须是 JSON 对象", request=request)

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return _error_response(400, "prompt 不能为空", request=request)
    requested_model = str(payload.get("model") or DEFAULT_IMAGE_MODEL)
    if "image" not in requested_model.lower():
        requested_model = DEFAULT_IMAGE_MODEL
    model_id = resolve_model_id(requested_model)

    gemini_req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text=prompt)])],
    )
    try:
        resp = await _do_generate_content(model_id, gemini_req, client)
    except Exception as exc:
        return _error_from_exc(exc, request)

    data: list[dict[str, Any]] = []
    for candidate in resp.candidates:
        for part in candidate.content.parts:
            if part.inlineData is not None:
                data.append(
                    {"b64_json": part.inlineData.data, "revised_prompt": prompt}
                )
    if not data:
        text_parts = [
            part.text
            for candidate in resp.candidates
            for part in candidate.content.parts
            if part.text
        ]
        return _error_response(
            502,
            "上游未返回图片数据: " + (" ".join(text_parts)[:400] or "empty response"),
            "upstream_error",
            request=request,
        )
    return JSONResponse(content={"created": int(time.time()), "data": data})


@router.post("/v1/embeddings")
async def embeddings(request: Request):
    return _error_response(
        400,
        "本网关基于 Google AI Studio，不支持 /v1/embeddings；请使用 /v1/chat/completions 或 Gemini 原生 /v1beta 接口。",
        "invalid_request_error",
        request=request,
    )


@public_router.get("/v1/models/", include_in_schema=False)
@public_router.get("/v1/models")
async def list_models(
    runtime_state: Any = Depends(get_runtime_state),
    full: bool = False,
):
    """OpenAI 模型列表（与 /v1beta/models 同源）。

    默认只列对话模型 × 三个变体（约 50 条，避免客户端下拉框截断）；
    ``?full=1`` 返回完整列表（含非对话模型与基础名）。
    """
    from aistudio_api.api.routes_models import _model_list_options
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    discovered = await model_discovery.get_models(session=session)
    from aistudio_api.application.enhancements import build_model_variants

    expanded = build_model_variants(
        discovered,
        prefix_models=False,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    created = int(time.time())
    data = []
    for item in expanded:
        raw_id = str(item.get("id") or item.get("name") or "")
        clean_id = raw_id.removeprefix("models/")
        if not clean_id:
            continue
        data.append(
            {
                "id": clean_id,
                "object": "model",
                "created": created,
                "owned_by": "google-aistudio",
            }
        )
    return {"object": "list", "data": data}


@public_router.get("/v1/models/{model_id:path}")
async def get_model(
    model_id: str,
    request: Request,
    runtime_state: Any = Depends(get_runtime_state),
):
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    clean = model_id.removeprefix("models/")
    info = await model_discovery.get_model_by_id(clean, session=session)
    if info is None:
        return _error_response(404, f"模型不存在: {clean}", "not_found_error", request=request)
    return {
        "id": clean,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "google-aistudio",
    }
