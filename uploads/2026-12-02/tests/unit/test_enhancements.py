"""抗截断 / 假流式 / 模型名解析的单元测试。"""

from __future__ import annotations

import pytest

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiGenerateContentResponse,
    GeminiPartResponse,
    GeminiUsageMetadata,
)
from aistudio_api.api.schemas import (
    GeminiGenerateContentRequest,
)
from aistudio_api.application.enhancements import (
    apply_flags_to_request,
    merge_responses,
    resolve_flags,
    split_model_flags,
    split_text_for_stream,
)
from aistudio_api.infrastructure.gateway.model_discovery import ModelDiscoveryService


def _resp(
    text: str, finish: str, *, prompt: int = 10, completion: int = 20
) -> GeminiGenerateContentResponse:
    return GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(parts=[GeminiPartResponse(text=text)]),
                finishReason=finish,
            )
        ],
        usageMetadata=GeminiUsageMetadata(
            promptTokenCount=prompt,
            candidatesTokenCount=completion,
            thoughtsTokenCount=0,
            totalTokenCount=prompt + completion,
        ),
        modelVersion="models/synthetic",
        responseId="rid",
    )


def test_output_tool_unwrap_returns_plain_text():
    from aistudio_api.application.enhancements import (
        apply_output_tool_result,
        args_to_text,
        inject_output_instruction,
        inject_output_tool,
    )

    req = GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "写长文"}]}]}
    )
    flags = resolve_flags(model_id="gemini-3.8-flash-nt")
    new_req, tool = inject_output_tool(req, flags)
    assert tool == "output_text"
    assert new_req.tools is not None
    declarations = new_req.tools[0].functionDeclarations or []
    assert declarations[0]["name"] == "output_text"
    assert "content" in (declarations[0].get("parameters") or {})["properties"]

    with_instruction = inject_output_instruction(new_req, flags)
    assert with_instruction.systemInstruction is not None
    assert "output_text" in (with_instruction.systemInstruction.parts[-1].text or "")

    resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    parts=[
                        GeminiPartResponse(
                            functionCall={
                                "name": "output_text",
                                "args": {"content": "完整正文内容"},
                            },
                            thoughtSignature="sig",
                        )
                    ]
                ),
                finishReason="STOP",
            )
        ]
    )
    unwrapped = apply_output_tool_result(resp, tool)
    parts = unwrapped.candidates[0].content.parts
    assert len(parts) == 1
    assert parts[0].text == "完整正文内容"
    assert parts[0].functionCall is None
    assert unwrapped.candidates[0].finishReason == "STOP"

    # 参数兼容：JSON 字符串 / 裸字符串
    assert args_to_text('{"content":"abc"}') == "abc"
    assert args_to_text("abc") == "abc"
    assert args_to_text({"text": "xyz"}) == "xyz"


def test_text_mode_does_not_inject_tool():
    from aistudio_api.application.enhancements import inject_output_tool

    req = GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
    )
    flags = resolve_flags(
        model_id="gemini-3.8-flash-nt", payload={"anti_truncation_mode": None}
    )
    flags.mode = "text"
    unchanged, tool = inject_output_tool(req, flags)
    assert tool is None
    assert unchanged.tools is None


def test_split_model_flags_strips_suffixes():
    base, flags, hits = split_model_flags("gemini-3.8-flash-nt-fake")
    assert base == "gemini-3.8-flash"
    assert flags == {"anti_truncation": True, "fake_stream": True}
    assert hits == ["-fake", "-nt"]

    base, flags, _ = split_model_flags("gemini-3.8-flash-no-nt")
    assert base == "gemini-3.8-flash"
    assert flags == {"anti_truncation": False}


def test_resolve_flags_precedence(monkeypatch):
    monkeypatch.setattr(
        "aistudio_api.application.enhancements._config_section",
        lambda: (
            {
                "enabled": True,
                "max_rounds": 2,
                "continue_prompt": "继续",
                "ignore_client_max_tokens": True,
            },
            {"enabled": False, "chunk_chars": 8, "chunk_delay_ms": 0},
        ),
    )
    flags = resolve_flags(model_id="gemini-3.8-flash")
    assert flags.anti_truncation is True
    assert flags.max_rounds == 2
    assert flags.fake_stream is False

    # 模型名后缀覆盖
    flags = resolve_flags(model_id="gemini-3.8-flash-fake-no-nt")
    assert flags.fake_stream is True
    assert flags.anti_truncation is False
    assert flags.model_hint == "gemini-3.8-flash"

    # 请求体字段优先级最高
    flags = resolve_flags(
        model_id="gemini-3.8-flash",
        payload={
            "fake_stream": True,
            "anti_truncation": False,
            "fake_stream_chunk_chars": 4,
        },
    )
    assert flags.fake_stream is True
    assert flags.anti_truncation is False
    assert flags.chunk_chars == 4


def test_apply_flags_drops_max_tokens():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "generationConfig": {"maxOutputTokens": 64},
        }
    )
    flags = resolve_flags(model_id="gemini-3.8-flash")
    stripped = apply_flags_to_request(req, flags)
    assert stripped.generationConfig.maxOutputTokens is None  # type: ignore[union-attr]

    kept = resolve_flags(
        model_id="gemini-3.8-flash", payload={"anti_truncation": False}
    )
    unchanged = apply_flags_to_request(req, kept)
    assert unchanged.generationConfig.maxOutputTokens == 64  # type: ignore[union-attr]


def test_merge_responses_concatenates_and_sums_usage():
    merged = merge_responses(
        [
            _resp("第一段", "MAX_TOKENS", prompt=10, completion=20),
            _resp("第二段", "STOP", prompt=5, completion=7),
        ]
    )
    text = "".join(part.text or "" for part in merged.candidates[0].content.parts)
    assert text == "第一段第二段"
    assert merged.candidates[0].finishReason == "STOP"
    assert merged.usageMetadata is not None
    assert merged.usageMetadata.promptTokenCount == 15
    assert merged.usageMetadata.candidatesTokenCount == 27
    assert merged.usageMetadata.totalTokenCount == 42


def test_split_text_for_stream_is_lossless_and_chunked():
    text = "杭州是一座历史悠久的城市🌉，西湖闻名天下。"
    chunks = split_text_for_stream(text, 6)
    assert "".join(chunks) == text
    assert all(len(chunk) <= 6 for chunk in chunks)


@pytest.mark.asyncio
async def test_resolve_available_model_maps_legacy_and_openai_names(monkeypatch):
    service = ModelDiscoveryService()

    async def fake_models(*_args, **_kwargs):
        return [
            {"id": "models/gemini-3.8-flash"},
            {"id": "models/gemini-flash-latest"},
            {"id": "models/gemini-4-argon"},
        ]

    monkeypatch.setattr(service, "get_models", fake_models)

    resolved, note = await service.resolve_available_model("gemini-3.8-flash")
    assert resolved == "gemini-3.8-flash"
    assert note is None

    resolved, note = await service.resolve_available_model("gemini-3.7-flash")
    assert resolved == "gemini-3.8-flash"
    assert note and note.startswith("alias:")

    resolved, note = await service.resolve_available_model("gpt-4o")
    assert resolved == "gemini-3.8-flash"

    resolved, note = await service.resolve_available_model("who-knows-what")
    assert resolved == "gemini-flash-latest"
    assert note and note.startswith("fallback:")


def test_model_variants_expose_three_flavors():
    from aistudio_api.application.enhancements import build_model_variants

    base = [{"id": "models/gemini-3.8-flash", "displayName": "Gemini 3.8 Flash"}]
    gemini_variants = build_model_variants(base, prefix_models=True)
    ids = [str(item["id"]) for item in gemini_variants]
    # 每个基础模型恰好三个变体，不额外列基础名
    assert ids == [
        "models/gemini-3.8-flash-流式",
        "models/gemini-3.8-flash-假流式",
        "models/gemini-3.8-flash-抗截断",
    ]
    assert len(gemini_variants) == 3
    labels = [str(item["displayName"]) for item in gemini_variants]
    assert any("流式" in label for label in labels)
    assert any("假流式" in label for label in labels)
    assert any("抗截断" in label for label in labels)

    openai_variants = build_model_variants(base, prefix_models=False)
    assert [str(item["id"]) for item in openai_variants] == [
        "gemini-3.8-flash-流式",
        "gemini-3.8-flash-假流式",
        "gemini-3.8-flash-抗截断",
    ]


def test_stream_suffix_forces_real_stream():
    # 中文后缀（对外）与英文后缀（兼容）都要能识别
    base_zh, flags_zh, _ = split_model_flags("gemini-3.8-flash-流式")
    assert base_zh == "gemini-3.8-flash"
    assert flags_zh == {"fake_stream": False, "force_stream": True}

    base, flags, hits = split_model_flags("gemini-3.8-flash-stream")
    assert base == "gemini-3.8-flash"
    assert flags == {"fake_stream": False, "force_stream": True}
    assert hits == ["-stream"]

    resolved = resolve_flags(model_id="gemini-3.8-flash-stream")
    assert resolved.force_stream is True
    assert resolved.fake_stream is False


def test_continue_tool_carries_thought_signature():
    from aistudio_api.application.enhancements import (
        build_continue_turns,
        response_continue_signature,
    )

    resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    parts=[
                        GeminiPartResponse(text="已完成一半"),
                        GeminiPartResponse(
                            functionCall={"name": "continue_generation", "args": {}},
                            thoughtSignature="sig-abc",
                        ),
                    ]
                ),
                finishReason="STOP",
            )
        ]
    )
    assert response_continue_signature(resp, "continue_generation") == "sig-abc"
    model_turn, user_turn = build_continue_turns(
        "已完成一半", "continue_generation", "sig-abc"
    )
    call_part = model_turn.parts[-1]
    assert call_part.functionCall is not None
    assert call_part.thoughtSignature == "sig-abc"
    assert user_turn.parts[0].functionResponse is not None


@pytest.mark.asyncio
async def test_duplicate_slash_path_is_normalized():
    import httpx

    from aistudio_api.api.app import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1//models")
    assert response.status_code == 200
    assert response.json()["object"] == "list"
