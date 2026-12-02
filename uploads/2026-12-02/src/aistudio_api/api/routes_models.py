"""Models and metadata routes."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.api.response_models import (
    GeminiModelListResponse,
    GeminiModelResponse,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.models")

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState
# 模型列表对客户端必须可读：很多客户端在填 Key 之前就会先探测 /models 与 /v1beta/models
public_router = APIRouter()
router = public_router


def _to_gemini_model(model_data: Mapping[str, object]) -> GeminiModelResponse:
    raw_id = str(model_data.get("id") or model_data.get("name") or "")
    clean_id = raw_id.removeprefix("models/")
    name = f"models/{clean_id}"
    version = str(model_data.get("version") or "001")
    display_name = str(model_data.get("displayName") or clean_id)
    description = str(model_data.get("description") or f"Google {display_name} model")
    input_tokens = int(str(model_data.get("inputTokenLimit") or 1048576))
    output_tokens = int(str(model_data.get("outputTokenLimit") or 8192))
    raw_methods = model_data.get("supportedGenerationMethods")
    methods = (
        [str(x) for x in raw_methods]
        if isinstance(raw_methods, list) and raw_methods
        else [
            "generateContent",
            "countTokens",
            "createCachedContent",
        ]
    )
    raw_temp = model_data.get("temperature")
    temperature = (
        float(raw_temp)
        if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool)
        else 1.0
    )
    raw_top_p = model_data.get("topP")
    top_p = (
        float(raw_top_p)
        if isinstance(raw_top_p, (int, float)) and not isinstance(raw_top_p, bool)
        else 0.95
    )
    raw_top_k = model_data.get("topK")
    top_k = (
        int(raw_top_k)
        if isinstance(raw_top_k, (int, float)) and not isinstance(raw_top_k, bool)
        else 64
    )
    return GeminiModelResponse(
        name=name,
        version=version,
        displayName=display_name,
        description=description,
        inputTokenLimit=input_tokens,
        outputTokenLimit=output_tokens,
        supportedGenerationMethods=methods,
        temperature=temperature,
        topP=top_p,
        topK=top_k,
    )


def _model_list_options(*, full: bool = False) -> dict[str, object]:
    """模型列表展开参数：默认只列对话模型 × 三个变体，并限制总条数。

    SillyTavern 之类的客户端下拉框只能显示约 60 条，列表太长会导致后面的模型
    根本选不到，所以默认做了收敛；``?full=1`` 可拿完整列表（含非对话模型与基础名）。
    """
    if full:
        return {
            "include_base": True,
            "chat_only": False,
            "max_entries": 0,
        }
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
    )

    raw = get_configured_enhancements().get("model_list")
    opts = raw if isinstance(raw, dict) else {}
    try:
        max_entries = int(str(opts.get("max_entries", 60)))
    except (TypeError, ValueError):
        max_entries = 60
    return {
        "include_base": bool(opts.get("include_base", False)),
        "chat_only": bool(opts.get("chat_only", True)),
        "max_entries": max(0, max_entries),
    }


@router.get(
    "/v1beta/models/", response_model=GeminiModelListResponse, include_in_schema=False
)
@router.get("/v1beta/models", response_model=GeminiModelListResponse)
async def list_models(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    full: bool = False,
) -> GeminiModelListResponse:
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.enhancements import build_model_variants
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    discovered = await model_discovery.get_models(session=session)
    # 每个对话模型暴露「流式 / 假流式 / 抗截断」三个变体
    expanded = build_model_variants(
        discovered,
        prefix_models=True,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    models = [_to_gemini_model(item) for item in expanded]
    logger.debug("返回模型列表: count=%d, full=%s", len(models), full)
    return GeminiModelListResponse(models=models)


@router.get("/models/", include_in_schema=False)
@router.get("/models")
async def list_models_compat(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    full: bool = False,
) -> dict[str, object]:
    """把 ``/models``（少写 /v1 的客户端）也接住。

    同时返回 OpenAI 与 Gemini 两种结构，任何客户端都能解析：
    ``{"object":"list","data":[{id,...}], "models":[{name,...}]}``
    """
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.application.enhancements import build_model_variants
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    discovered = await model_discovery.get_models(session=session)
    expanded = build_model_variants(
        discovered,
        prefix_models=False,
        **_model_list_options(full=full),  # type: ignore[arg-type]
    )
    gemini = [
        _to_gemini_model({**item, "name": f"models/{item['id']}"}).model_dump(
            mode="json", exclude_none=True
        )
        for item in expanded
        if item.get("id")
    ]
    current = int(time.time())
    openai_entries = [
        {
            "id": str(item["id"]).removeprefix("models/"),
            "object": "model",
            "created": current,
            "owned_by": "google-aistudio",
        }
        for item in expanded
        if item.get("id")
    ]
    logger.debug("返回兼容模型列表: count=%d", len(openai_entries))
    return {"object": "list", "data": openai_entries, "models": gemini}


@router.get("/models/{model_id:path}")
async def get_model_compat(
    model_id: str,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """``/models/{id}`` 兼容形态（OpenAI 字段 + Gemini 字段并存）。"""
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    clean = model_id.removeprefix("models/")
    info = await model_discovery.get_model_by_id(clean, session=session)
    if info is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"模型不存在: {clean}")
    gemini_model = _to_gemini_model(info).model_dump(mode="json", exclude_none=True)
    return {
        "id": clean,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "google-aistudio",
        "name": gemini_model.get("name"),
        "displayName": gemini_model.get("displayName"),
        "description": gemini_model.get("description"),
    }


@router.get("/v1beta/models/{model_id:path}", response_model=GeminiModelResponse)
async def get_model(
    model_id: str,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> GeminiModelResponse:
    session = runtime_state.client.session if runtime_state.client else None
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    model_info = await model_discovery.get_model_by_id(model_id, session=session)
    if model_info is not None:
        logger.debug("返回模型详情: model=%s", model_id)
        return _to_gemini_model(model_info)
    logger.warning("模型不存在: model=%s", model_id)
    raise HTTPException(status_code=404, detail="Model not found")
