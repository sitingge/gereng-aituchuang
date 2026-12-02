"""Gemini-compatible application service handlers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Literal

from anyio import CancelScope
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiDecisionModalityUsage,
    GeminiDecisionUsageResponse,
    GeminiGenerateContentResponse,
    GeminiUsageMetadata,
)
from aistudio_api.api.responses import to_gemini_parts, to_gemini_usage_metadata
from aistudio_api.api.schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    ensure_active_account,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.chat_service import (
    NormalizedGeminiRequest,
    normalize_gemini_request,
)
from aistudio_api.application.enhancements import (
    EnhancementFlags,
    apply_flags_to_request,
    apply_output_tool_result,
    args_to_text,
    build_continue_turns,
    inject_output_instruction,
    inject_output_tool,
    merge_responses,
    resolve_flags,
    response_continue_called,
    response_continue_signature,
    response_output_text,
    response_visible_text,
    strip_continue_calls,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AistudioError,
    AuthError,
    RequestError,
    SessionExpiredError,
    StaleSessionError,
    TransportError,
    UsageLimitExceeded,
    is_transient_rpc_error,
    parse_upstream_grpc_error,
)
from aistudio_api.infrastructure.account.account_store import AccountMeta
from aistudio_api.infrastructure.gateway.client import (
    AIStudioClient,
    PreparedRequest,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


def _request_context_snapshot(client: AIStudioClient) -> SessionContext:
    """在签名前绑定本次账号，未知来源用空上下文阻止回退到新活跃账号。"""
    session = getattr(client, "session", None)
    context = getattr(session, "active_context", None) if session is not None else None
    return context if isinstance(context, SessionContext) else SessionContext()


def _request_account(
    request_ctx: SessionContext | None,
) -> tuple[AccountMeta | None, str | None]:
    """按本次请求凭据定位账号，显式未知来源不能落到新的全局账号。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return None, None
    if request_ctx is not None:
        if not request_ctx.auth_file:
            return None, None
        account_id = Path(request_ctx.auth_file).parent.name
        return account_svc.get_account(account_id), account_id
    account = account_svc.get_active_account()
    return account, account.id if account else None


def _is_request_generation_current(request_ctx: SessionContext | None) -> bool:
    """认证结果只能影响生成该请求时使用的 Cookie 代际。"""
    account_svc = runtime_state.account_service
    if request_ctx is None or not request_ctx.auth_file or account_svc is None:
        return True
    return bool(
        account_svc.is_cookie_generation_current(
            Path(request_ctx.auth_file).parent.name, request_ctx.cookie_id
        )
    )


def _record_request_rotator_event(
    event: Literal["auth_error", "rate_limited", "error", "success", "network"],
    *,
    model: str,
    request_ctx: SessionContext | None,
    usage: dict[str, object] | None = None,
) -> None:
    """只记录本次请求的当前代际账号，未知或已删除来源不影响新活跃账号。"""
    if request_ctx is None:
        record_rotator_event(event, model=model, usage=usage)
        return
    if not request_ctx.auth_file:
        return
    account, account_id = _request_account(request_ctx)
    rotator = runtime_state.rotator
    if (
        account is None
        or account_id is None
        or rotator is None
        or not _is_request_generation_current(request_ctx)
    ):
        return
    record_rotator_event(event, model=model, usage=usage, account_id=account_id)


def _is_prepared_binding_current(prepared: PreparedRequest) -> bool:
    """重放缓存签名时核对账户启用状态、代际、登录索引与订阅权益。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return True
    ctx = prepared.ctx
    account = account_svc.get_active_account()
    if (
        ctx is None
        or not ctx.auth_file
        or account is None
        or not account.enabled
        or Path(ctx.auth_file).parent.name != account.id
        or not _is_request_generation_current(ctx)
        or ctx.auth_user != account.auth_user
    ):
        return False
    from aistudio_api.infrastructure.account.cookie_parser import normalize_benefit_tier

    return normalize_benefit_tier(ctx.tier) == normalize_benefit_tier(account.tier)


async def _prepare_content_request(
    client: AIStudioClient,
    normalized: NormalizedGeminiRequest,
    prepared: PreparedRequest | None,
    *,
    force_recreate_signer: bool = False,
    ctx: SessionContext | None = None,
) -> PreparedRequest:
    """显式持有本次签名快照，普通与流式请求共用相同的上下文绑定。"""
    if prepared is not None and not force_recreate_signer:
        if _is_prepared_binding_current(prepared):
            return prepared
        logger.info("缓存签名的账户绑定已变化，重新准备请求")
    if isinstance(ctx, SessionContext):
        return await client.prepare_request(
            model=normalized.model,
            contents=normalized.contents,
            system_instruction_content=normalized.system_instruction,
            tools=normalized.tools,
            tool_config=normalized.tool_config,
            safety_settings=normalized.safety_settings,
            temperature=normalized.temperature,
            top_p=normalized.top_p,
            top_k=normalized.top_k,
            max_tokens=normalized.max_tokens,
            generation_config_overrides=normalized.generation_config_overrides,
            force_recreate_signer=force_recreate_signer,
            ctx=ctx,
        )
    return await client.prepare_request(
        model=normalized.model,
        contents=normalized.contents,
        system_instruction_content=normalized.system_instruction,
        tools=normalized.tools,
        tool_config=normalized.tool_config,
        safety_settings=normalized.safety_settings,
        temperature=normalized.temperature,
        top_p=normalized.top_p,
        top_k=normalized.top_k,
        max_tokens=normalized.max_tokens,
        generation_config_overrides=normalized.generation_config_overrides,
        force_recreate_signer=force_recreate_signer,
    )


AUTH_403_MAX_RETRIES = (
    5  # 403 阶梯重试机制：前 2 次重放，后 2 次重新签名，最后 1 次切号
)

# 上游一个字都没给（安全拦截 / 空候选）时，宁可回一句可读提示，也不要把
# finishReason=SAFETY + 零 parts 直接甩给客户端（Gemini 原生协议客户端会判定整轮失败）。
EMPTY_RESPONSE_FALLBACK_TEXT = (
    "（上游这次没有返回内容：常见于模型侧安全拦截或空候选。"
    "网关已自动重试；若仍为空请直接重发。）"
)

# 这些中止原因不向客户端暴露：内容已经补上或走了兜底提示，继续报会打断客户端整轮任务。
_CLIENT_SUPPRESSED_FINISH_REASONS = {
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
    "IMAGE_RECITATION",
}


async def resolve_model_path(model_path: str, client: AIStudioClient) -> str:
    """把请求里的模型名解析成上游真实存在的模型 ID（兼容旧文档名/第三方别名）。"""
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    session = getattr(client, "session", None)
    try:
        resolved, note = await model_discovery.resolve_available_model(
            model_path, session=session
        )
    except Exception as exc:  # 解析失败不阻断请求，交给上游按原名处理
        logger.debug("模型名解析失败，沿用原名: %s (%s)", model_path, exc)
        return model_path
    if note:
        logger.warning("模型名已替换: %s", note)
    return resolved or model_path


def response_text(resp: GeminiGenerateContentResponse) -> str:
    """取出响应里的正文（不含思维链）。"""
    chunks: list[str] = []
    for candidate in resp.candidates:
        for part in candidate.content.parts:
            if part.text and not part.thought:
                chunks.append(part.text)
    return "".join(chunks)


def _response_finish(resp: GeminiGenerateContentResponse) -> str:
    if not resp.candidates:
        return "STOP"
    return str(resp.candidates[0].finishReason or "STOP").upper()


def _accumulate_usage(
    base: dict[str, object] | None, extra: GeminiUsageMetadata
) -> dict[str, object]:
    """把续写轮次的用量累加进流式 usage 字典（键与 OpenAI/网关统计口径一致）。"""
    out = dict(base or {})

    def _add(key: str, value: object) -> None:
        try:
            out[key] = int(str(out.get(key) or 0)) + int(str(value or 0))
        except (TypeError, ValueError):
            return

    _add("prompt_tokens", extra.promptTokenCount)
    _add("completion_tokens", extra.candidatesTokenCount)
    _add("total_tokens", extra.totalTokenCount)
    details = out.get("completion_tokens_details")
    details_dict = dict(details) if isinstance(details, dict) else {}
    reasoning_total = int(details_dict.get("reasoning_tokens") or 0) + int(
        extra.thoughtsTokenCount or 0
    )
    if reasoning_total:
        details_dict["reasoning_tokens"] = reasoning_total
        out["completion_tokens_details"] = details_dict
    return out


async def generate_with_continuation(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    flags: EnhancementFlags,
    *,
    track_activity: bool = True,
) -> GeminiGenerateContentResponse:
    """非流式生成 + 抗截断（外层登记调用活动：模型 / 方式 / token / 耗时）。"""
    from aistudio_api.infrastructure.utils import activity_log
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    if not track_activity:
        return await _generate_inner(model_path, req, client, flags)

    acc = current_attempt_account() or {}
    entry_id = activity_log.begin(
        model=model_path,
        mode=(
            "抗截断"
            if flags.anti_truncation
            else ("假流式" if flags.fake_stream else "同步")
        ),
        protocol=activity_log.current_protocol(),
        stream=False,
        account_id=acc.get("account_id"),
        account_email=acc.get("account_email"),
        auth_user=acc.get("auth_user"),
    )
    try:
        resp = await _generate_inner(model_path, req, client, flags)
    except Exception as exc:
        activity_log.finish(
            entry_id,
            status="error",
            error=f"{type(exc).__name__}: {exc}",
            http_status=getattr(exc, "status", None),
        )
        raise
    usage = getattr(resp, "usageMetadata", None)
    activity_log.finish(
        entry_id,
        status="ok",
        http_status=200,
        prompt_tokens=getattr(usage, "promptTokenCount", 0) if usage else 0,
        completion_tokens=getattr(usage, "candidatesTokenCount", 0) if usage else 0,
        total_tokens=getattr(usage, "totalTokenCount", 0) if usage else 0,
        model=getattr(resp, "modelVersion", None) or model_path,
        account_id=acc.get("account_id"),
        account_email=acc.get("account_email"),
        auth_user=acc.get("auth_user"),
    )
    return resp


async def _generate_inner(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    flags: EnhancementFlags,
) -> GeminiGenerateContentResponse:
    """非流式生成 + 抗截断（内部实现，不含活动统计）。

    三种截断形态分别处理：
    1. **模型主动调用「继续生成」工具**（tool 模式）→ 把 `模型输出 + functionCall`
       与网关的 `functionResponse` 追加进历史后继续，最后拼接并把该工具调用从结果里摘掉；
    2. **预算被思维链吃光**（正文很短或为空）→ 放大 ``maxOutputTokens`` 重试；
    3. **正文被真实截断**且模型没调用工具 → 追加用户「继续」消息续写（text 模式兜底）。
    """
    from aistudio_api.api.schemas import GeminiContent, GeminiPart

    mode = (flags.mode or "").strip().lower()
    req = apply_flags_to_request(req, flags)  # type: ignore[assignment]

    # 抗截断（工具输出模式）：让模型把正文写进函数调用参数，只发一次请求，不做任何续写
    if flags.anti_truncation and mode in ("tool_output", "tool"):
        req, output_tool = inject_output_tool(req, flags)
        req = inject_output_instruction(req, flags)
        resp = await _do_generate_content(model_path, req, client)
        if output_tool:
            tool_text = response_output_text(resp, output_tool)
            if tool_text is not None:
                logger.info(
                    "抗截断(工具输出): 正文取自 %s 参数，长度=%d (model=%s)",
                    output_tool,
                    len(tool_text),
                    model_path,
                )
            resp = apply_output_tool_result(resp, output_tool)
        return resp  # type: ignore[return-value]

    req, continue_tool = inject_output_tool(req, flags)
    committed: list[GeminiGenerateContentResponse] = []
    contents = list(req.contents)
    rounds = max(0, int(flags.max_rounds)) if flags.anti_truncation else 0
    total_chars = 0
    continue_sig: str | None = None

    for index in range(rounds + 1):
        current = (
            req if index == 0 else req.model_copy(update={"contents": list(contents)})
        )
        resp = await _do_generate_content(model_path, current, client)
        text = response_visible_text(resp)
        finish = _response_finish(resp)
        tool_called = response_continue_called(resp, continue_tool)

        # 1) 模型自己调用了「继续生成」工具：追加「模型输出 + 工具回执」后继续
        if tool_called and index < rounds:
            committed.append(resp)
            total_chars += len(text)
            continue_sig = response_continue_signature(resp, continue_tool)
            model_turn, user_turn = build_continue_turns(
                text, continue_tool or "", continue_sig
            )
            contents = [*list(contents), model_turn, user_turn]
            logger.info(
                "抗截断(工具调用): 第 %d 轮，模型调用 %s，已获 %d 字 (model=%s)",
                index + 1,
                continue_tool,
                total_chars,
                model_path,
            )
            continue

        if finish != "MAX_TOKENS":
            committed.append(resp)
            total_chars += len(text)
            if index > 0:
                logger.info(
                    "抗截断完成: 续写=%d 轮, 总字符=%d, 末轮 finish=%s",
                    index,
                    total_chars,
                    finish,
                )
            break

        if index >= rounds:
            committed.append(resp)
            total_chars += len(text)
            logger.info(
                "抗截断：已达最大轮数 %d，仍为 MAX_TOKENS（总字符=%d）",
                rounds,
                total_chars,
            )
            break

        generation_config = current.generationConfig
        current_limit = (
            generation_config.maxOutputTokens if generation_config is not None else None
        )
        # 2) 正文太短 → 预算被思维链吃光：放大预算重跑同一请求，本轮文本丢弃（否则会重复）
        if len(text) < 200 and current_limit:
            bumped = min(32768, max(512, int(current_limit) * 2))
            req = req.model_copy(
                update={
                    "generationConfig": generation_config.model_copy(
                        update={"maxOutputTokens": bumped}
                    )
                }
            )
            contents = list(req.contents)
            logger.info(
                "抗截断：正文仅 %d 字，判定预算不足，maxOutputTokens %s -> %s 重跑（丢弃本轮文本）",
                len(text),
                current_limit,
                bumped,
            )
            continue

        # 3) 正文被真实截断：用「工具循环」式续写（模型没主动调用时也补一个合成调用回合）
        if text:
            committed.append(resp)
            total_chars += len(text)
            if continue_tool and continue_sig:
                model_turn, user_turn = build_continue_turns(
                    text, continue_tool, continue_sig
                )
                contents = [*list(contents), model_turn, user_turn]
            else:
                contents = [
                    *list(contents),
                    GeminiContent(role="model", parts=[GeminiPart(text=text)]),
                    GeminiContent(
                        role="user", parts=[GeminiPart(text=flags.continue_prompt)]
                    ),
                ]
            logger.info(
                "抗截断续写(%s): 第 %d 轮, 已达 %d 字 (model=%s)",
                "工具调用" if (continue_tool and continue_sig) else "文本",
                index + 1,
                total_chars,
                model_path,
            )
            continue

        logger.info("抗截断：正文为空且无可用预算，停止续写")
        break

    merged = merge_responses(committed)
    return strip_continue_calls(merged, continue_tool)  # type: ignore[return-value]


# 分钟级短冷却阈值：冷却时长不超过该值视为瞬时 RPM 限流，而非今日配额耗尽
SHORT_RATE_LIMIT_COOLDOWN_SECONDS = 600


class Auth403RetryManager:
    """403 阶梯重试管理器：前 2 次重放，后 2 次重新签名，最后 1 次切号。

    force_recreate_signer 用于通知本地 WAA IPC 签名器销毁僵死热 Worker 冷重建，
    由处理入口在当次请求中消费后立即归零，避免重复触发昂贵的冷启动。
    """

    def __init__(self, max_retries: int = AUTH_403_MAX_RETRIES) -> None:
        self.count: int = 0
        self.max_retries: int = max_retries
        self.current_prepared: PreparedRequest | None = None
        self.pinned_ctx: SessionContext | None = None
        self.force_recreate_signer: bool = False

    @staticmethod
    def _diagnostic_context(
        client: AIStudioClient,
        prepared: PreparedRequest | None,
        request_ctx: SessionContext | None,
    ) -> str:
        from aistudio_api.infrastructure.account.cookie_parser import (
            DEFAULT_BROWSER_USER_AGENT,
        )

        outer_ua = DEFAULT_BROWSER_USER_AGENT
        pool_state = ""
        if prepared is not None and isinstance(prepared.headers, dict):
            outer_ua = str(prepared.headers.get("User-Agent") or outer_ua)
        session = getattr(client, "session", None)
        signer = getattr(session, "_signer", None) if session is not None else None
        if signer is not None:
            pool_state = str(getattr(signer, "last_pool_state", "") or "")
        acc, acc_id = _request_account(request_ctx)
        auth_user = (
            acc.auth_user
            if acc is not None
            else (request_ctx.auth_user if request_ctx is not None else "0")
        )
        return (
            f"account={acc_id or 'unknown'}(u/{auth_user}), "
            f"signer=local_ipc, pool={pool_state or 'unknown'}, "
            f"ua={outer_ua[:48] or 'default'}"
        )

    async def handle_403(
        self,
        exc: Exception,
        *,
        model: str,
        client: AIStudioClient,
        request_ctx: SessionContext | None = None,
        has_yielded_data: bool = False,
    ) -> bool:
        if request_ctx is None and self.current_prepared is not None:
            request_ctx = self.current_prepared.ctx
        if not _is_request_generation_current(request_ctx):
            self.current_prepared = None
            self.pinned_ctx = None
            if not has_yielded_data:
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        if has_yielded_data:
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        diag = self._diagnostic_context(client, self.current_prepared, request_ctx)
        self.count += 1
        _record_request_rotator_event(
            "auth_error", model=model, request_ctx=request_ctx
        )

        # 1. 前 2 次 403: 重放已签名请求
        if self.count <= 2:
            # 本次快照由请求处理器绑定，不读取客户端共享的最近请求。
            self.force_recreate_signer = False
            logger.warning(
                "HTTP 403 重试 (%d/2 重放): model=%s, %s",
                self.count,
                model,
                diag,
            )
            return True

        # 2. 后 2 次 403: 尝试轮换 Cookie 并重新生成签名
        if self.count <= 4:
            self.current_prepared = None
            self.pinned_ctx = request_ctx
            if self.count == 3:
                account_svc = runtime_state.account_service
                active_acc, _ = _request_account(request_ctx)
                if (
                    account_svc is not None
                    and active_acc is not None
                    and hasattr(account_svc, "rotate_account_cookies")
                ):
                    try:
                        session = getattr(client, "session", None)
                        result = await account_svc.rotate_account_cookies(
                            active_acc.id, session
                        )
                        if result.get(
                            "stale"
                        ) is True or not _is_request_generation_current(request_ctx):
                            self.pinned_ctx = None
                            return True
                    except Exception:
                        pass
            self.force_recreate_signer = self.count == 3
            logger.warning(
                "HTTP 403 重试 (%d/2 重签): model=%s, force_recreate=%s, %s",
                self.count - 2,
                model,
                self.force_recreate_signer,
                diag,
            )
            return True

        # 3. 第 5 次 403: 切换备用账号
        if self.count == 5:
            self.current_prepared = None
            self.pinned_ctx = None
            self.force_recreate_signer = True
            _, failed_id = _request_account(request_ctx)
            if await try_switch_account(
                model=model,
                failed_account_id=failed_id,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            ):
                logger.warning(
                    "HTTP 403 切换备用账号重试: model=%s, %s",
                    model,
                    diag,
                )
                return True
            logger.error(
                "HTTP 403 且无可用备用账号，停止重试: model=%s, %s", model, diag
            )
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc


WIRE_TO_GEMINI_FINISH_REASON: dict[int, str] = {
    0: "FINISH_REASON_UNSPECIFIED",
    1: "STOP",
    2: "MAX_TOKENS",
    3: "SAFETY",
    4: "RECITATION",
    5: "OTHER",
    6: "LANGUAGE",
    7: "BLOCKLIST",
    8: "PROHIBITED_CONTENT",
    9: "SPII",
    10: "MALFORMED_FUNCTION_CALL",
    11: "IMAGE_SAFETY",
    12: "UNEXPECTED_TOOL_CALL",
    13: "TOO_MANY_TOOL_CALLS",
    14: "IMAGE_PROHIBITED_CONTENT",
    15: "IMAGE_OTHER",
    16: "NO_IMAGE",
    17: "IMAGE_RECITATION",
    18: "MISSING_THOUGHT_SIGNATURE",
}


def to_gemini_finish_reason(wire_code: int | str | None) -> str:
    if wire_code is None:
        return "STOP"
    if isinstance(wire_code, str):
        clean = wire_code.strip().upper()
        if not clean:
            return "STOP"
        if clean.isdigit():
            code_num = int(clean)
            if code_num == 22:
                return "STOP"
            return WIRE_TO_GEMINI_FINISH_REASON.get(
                code_num, "FINISH_REASON_UNSPECIFIED"
            )
        return clean
    if wire_code == 22:
        return "STOP"
    return WIRE_TO_GEMINI_FINISH_REASON.get(wire_code, "FINISH_REASON_UNSPECIFIED")


def clean_upstream_error_message(raw_msg: str) -> str:
    """Extract a clean, readable error message from Google/JSPB upstream error strings."""
    if not raw_msg:
        return ""
    text = raw_msg.strip()
    # 若不包含 JSPB/batchexecute 特征结构，直接保留原始错误文本
    if "[,[" not in text and "[null,[" not in text and not text.startswith("[,"):
        return text
    inner = text
    while True:
        m = re.match(r"^HTTP\s+\d+:\s*(.*)$", inner)
        if m:
            inner = m.group(1).strip()
        else:
            break
    _, msg = parse_upstream_grpc_error(inner)
    return msg or inner


def is_daily_quota_message(message: str) -> bool:
    """判断上游清理后的错误消息是否明确指向“日配额耗尽”。"""
    lowered = (message or "").casefold()
    return any(
        marker in lowered for marker in ("daily", "per day", "per_day", "perday")
    )


def active_account_cooldown_remaining(account_id: str | None, model: str) -> float:
    """查询账号在目标模型上的剩余冷却秒数，用于区分瞬时 RPM 限流与日配额耗尽。"""
    if not account_id:
        return 0.0
    rotator = runtime_state.rotator
    if rotator is None:
        return 0.0
    try:
        stats = rotator.get_account_stats(account_id)
        if stats is None:
            return 0.0
        return float(stats.get_cooldown_remaining(model))
    except Exception:
        return 0.0


# 网络/上游抖动类状态码：这类失败与账号额度无关，禁止写模型冷却
NETWORK_ERROR_STATUS = frozenset({408, 425, 500, 502, 503, 504})


def is_network_class_error(exc: Exception) -> bool:
    """判定异常是否属于网络/上游抖动（403 之外的 5xx、传输中断、超时）。

    这类故障只影响本次请求的连通性，不代表账号在该模型上的日额度耗尽，
    因此只能计入网络故障分并做「同账号退避 → 再轮询换号」处理。
    """
    if isinstance(exc, (TransportError, asyncio.TimeoutError, TimeoutError)):
        return True
    if isinstance(exc, RequestError):
        status = exc.status
        return status == 0 or status in NETWORK_ERROR_STATUS
    return False


_LAST_BROWSER_REFRESH: dict[str, float] = {}


def _allow_browser_refresh(account_id: str, cooldown_seconds: float = 600.0) -> bool:
    """浏览器刷新比较重（要起浏览器），同一账号 10 分钟内只试一次。"""
    import time as _time

    now = _time.time()
    if now - _LAST_BROWSER_REFRESH.get(account_id, 0.0) < cooldown_seconds:
        return False
    _LAST_BROWSER_REFRESH[account_id] = now
    return True

_LAST_401_REFRESH: dict[str, float] = {}


def _allow_401_refresh(account_id: str, cooldown_seconds: float = 300.0) -> bool:
    """401 后的 Cookie 续期重试限流：同一账号 5 分钟内只允许一次，避免打转。"""
    import time as _time

    now = _time.time()
    last = _LAST_401_REFRESH.get(account_id, 0.0)
    if now - last < cooldown_seconds:
        return False
    _LAST_401_REFRESH[account_id] = now
    return True

def classify_gemini_error_payload(exc: Exception) -> tuple[int, str, str]:
    """Extract standard Gemini HTTP status code, message, and status string from an exception."""
    if isinstance(exc, SessionExpiredError):
        return (
            401,
            "All accounts have expired sessions. Please import fresh cookies.",
            "UNAUTHENTICATED",
        )
    if isinstance(exc, AuthError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, UsageLimitExceeded):
        return 429, str(exc), "RESOURCE_EXHAUSTED"
    if isinstance(exc, (ValueError, RequestValidationError)):
        return 400, str(exc), "INVALID_ARGUMENT"
    if isinstance(exc, HTTPException):
        status = exc.status_code
        detail = exc.detail
        raw_msg = detail.get("message") if isinstance(detail, dict) else detail
        msg = str(raw_msg) if raw_msg is not None else ""
        clean_msg = clean_upstream_error_message(msg)
        status_map = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            500: "INTERNAL",
            502: "UNAVAILABLE",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }
        return (
            status,
            clean_msg,
            status_map.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, RequestError):
        status = exc.status if exc.status > 0 else 500
        clean_msg = clean_upstream_error_message(str(exc))
        status_map = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            500: "INTERNAL",
            502: "UNAVAILABLE",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }
        return (
            status,
            clean_msg,
            status_map.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, TransportError):
        return 502, str(exc), "UNAVAILABLE"
    if isinstance(exc, AistudioError):
        return 500, str(exc), "INTERNAL"
    return 500, str(exc), "INTERNAL"


async def handle_attempt_exception(
    exc: Exception,
    *,
    attempt: int,
    model_path: str,
    normalized_model: str | None,
    request_ctx: SessionContext | None = None,
    has_yielded_data: bool = False,
) -> bool:
    """Handle per-attempt error classification and account switching.

    Returns True if the operation should be retried, or raises HTTPException / re-raises.
    """
    target_model = normalized_model or model_path
    account_svc = runtime_state.account_service
    active_acc, failed_id = _request_account(request_ctx)
    # 把「本次尝试用的是哪个账号」写进上下文，后续 record_error 会自动带上
    from aistudio_api.infrastructure.utils.attempt_context import set_attempt_account

    set_attempt_account(
        account_id=failed_id
        or (getattr(active_acc, "id", None) if active_acc else None),
        email=getattr(active_acc, "email", None) if active_acc else None,
        auth_user=(
            getattr(active_acc, "auth_user", None)
            if active_acc is not None
            else (request_ctx.auth_user if request_ctx is not None else None)
        ),
        model=target_model,
        attempt=attempt,
    )
    if isinstance(exc, StaleSessionError):
        if not has_yielded_data:
            logger.info("请求凭据代际已更新，重新准备请求: model=%s", target_model)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc
    if isinstance(exc, AuthError) and not _is_request_generation_current(request_ctx):
        if not has_yielded_data:
            logger.info("忽略旧 Cookie 代际的认证结果: account=%s", failed_id)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc

    if isinstance(exc, ValueError):
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc

    if isinstance(exc, SessionExpiredError):
        if not has_yielded_data and account_svc is not None and active_acc is not None:
            # 遇到 401 时先探活会话并尝试轮换滚动 Cookie，若拿到新 PSIDTS 则原地重试
            try:
                from aistudio_api.infrastructure.account.cookie_parser import (
                    load_cookies_from_auth_file,
                    probe_aistudio_session,
                )

                auth_path = account_svc.get_account_auth_path(active_acc.id)
                cdict = load_cookies_from_auth_file(auth_path) if auth_path else {}
                if cdict:
                    alive, _ = await probe_aistudio_session(cdict)
                    if not _is_request_generation_current(request_ctx):
                        return True
                    if alive and hasattr(account_svc, "rotate_account_cookies"):
                        session = (
                            runtime_state.client.session
                            if runtime_state.client
                            else None
                        )
                        rot_res = await account_svc.rotate_account_cookies(
                            active_acc.id, session
                        )
                        if rot_res.get(
                            "stale"
                        ) is True or not _is_request_generation_current(request_ctx):
                            return True
                        if rot_res.get("ok") and _allow_401_refresh(active_acc.id):
                            logger.info(
                                "账号 %s 触发 401 后完成 Cookie 轮换(updated=%s)，原地重试",
                                active_acc.id,
                                rot_res.get("updated"),
                            )
                            return True
                    # 401 时统一走真实浏览器扩展无感知刷新（同号 10 分钟限流，不启 Playwright）
                    if _allow_browser_refresh(active_acc.id):
                        from aistudio_api.infrastructure.browser import (
                            extension_bridge,
                        )

                        br = await extension_bridge.request_refresh(
                            account_id=active_acc.id,
                            force_tab=True,
                            reason="401_recovery",
                            timeout=15.0,
                        )
                        if br.get("ok") and not br.get("needs_login"):
                            logger.info(
                                "账号 %s 触发 401 后扩展刷新成功（更新 %s 个账号），原地重试",
                                active_acc.id,
                                br.get("updated_count"),
                            )
                            return True
                        logger.warning(
                            "账号 %s 扩展刷新未成功: needs_login=%s, error=%s",
                            active_acc.id,
                            br.get("needs_login"),
                            br.get("error"),
                        )
            except Exception as rot_err:
                logger.debug("401 Cookie 轮换/浏览器刷新异常: %s", rot_err)

        if not _is_request_generation_current(request_ctx):
            return True
        logger.warning("账号登录态已失效: account=%s, %s", failed_id, exc)
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            is_session_expired=True,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            logger.info("已切换账号重试 (%d/%d)", attempt + 1, MAX_RETRIES)
            return True
        raise HTTPException(
            401,
            detail={
                "message": "All accounts encountered login redirect or expired sessions. Please import fresh cookies.",
                "type": "auth_error",
            },
        ) from exc

    if isinstance(exc, (AccountVerificationRequiredError, AccountRestrictedError)):
        if not _is_request_generation_current(request_ctx):
            if not has_yielded_data:
                logger.info("忽略旧 Cookie 代际的验证/受限结果: account=%s", failed_id)
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        _record_request_rotator_event(
            "auth_error", model=target_model, request_ctx=request_ctx
        )
        verification_needed = isinstance(exc, AccountVerificationRequiredError)
        if account_svc is not None and failed_id:
            auth_u = (
                active_acc.auth_user
                if active_acc is not None
                else (request_ctx.auth_user if request_ctx is not None else "0")
            )
            if verification_needed:
                # 打上「需人工验证」标记并停用；控制台会弹出提示和验证入口
                marked = account_svc.mark_needs_verification(failed_id, str(exc))
                logger.error(
                    "账号 %s (u/%s) 需要身份验证，已标记并停用 (needs_verification=%s)。"
                    "请用浏览器打开 https://aistudio.google.com 完成验证，"
                    "再到号池点「已完成验证」恢复。详情: %s",
                    failed_id,
                    auth_u,
                    bool(marked and marked.needs_verification),
                    exc,
                )
            else:
                disabled = account_svc.toggle_account_enabled(failed_id, False)
                logger.error(
                    "账号 %s (u/%s) 服务受限，已自动禁用 (disabled=%s): %s",
                    failed_id,
                    auth_u,
                    disabled is not None and not disabled.enabled,
                    exc,
                )
        if not has_yielded_data and await try_switch_account(
            model=target_model,
            failed_account_id=failed_id,
            expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
        ):
            logger.info("已切换账号重试 (%d/%d)", attempt + 1, MAX_RETRIES)
            return True
        if verification_needed:
            from aistudio_api.domain.errors import is_captcha_challenge_payload

            target = failed_id or "当前账号"
            captcha = is_captcha_challenge_payload(str(exc))
            if captcha:
                message = (
                    f"账号 {target} 触发了 Google reCAPTCHA 人机验证（手机扫码那种），"
                    "本请求已中止。请用浏览器（同一出口 IP）打开 "
                    "https://aistudio.google.com ，用手机扫描页面上的二维码完成验证，"
                    "通过后重新导出该账号 Cookie 并导入，再到号池点「已完成验证」。"
                )
            else:
                message = (
                    f"账号 {target} 需要完成 Google 身份验证，本请求已中止。"
                    "请用浏览器打开 https://aistudio.google.com 完成验证"
                    "（保持与导入 Cookie 时一致的网络出口），"
                    "然后到号池管理点「已完成验证」恢复该账号。"
                )
            raise HTTPException(
                403,
                detail={
                    "message": message,
                    "type": "account_verification_required",
                    "verification_kind": "captcha" if captcha else "account",
                    "verification_url": "https://aistudio.google.com/",
                    "account_id": failed_id,
                },
            ) from exc
        raise HTTPException(403, detail={"message": str(exc), "type": "auth_error"}) from exc

    if isinstance(exc, AuthError):
        logger.warning("账号权限被拒绝 (HTTP 403): %s", exc)
        _record_request_rotator_event(
            "auth_error", model=target_model, request_ctx=request_ctx
        )

        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc

    if isinstance(exc, UsageLimitExceeded):
        runtime_state.record(target_model, "rate_limited")
        _record_request_rotator_event(
            "rate_limited", model=target_model, request_ctx=request_ctx
        )
        upstream_detail = clean_upstream_error_message(str(exc))
        logger.warning(
            "账号触发 429 限流: model=%s, detail=%s", target_model, upstream_detail
        )
        if not has_yielded_data and await try_switch_account(
            model=target_model, failed_account_id=failed_id
        ):
            logger.warning(
                "触发 429 限流，切换账号重试 (%d/%d): model=%s",
                attempt + 1,
                MAX_RETRIES,
                target_model,
            )
            return True
        cooldown_remaining = active_account_cooldown_remaining(failed_id, target_model)
        is_daily_quota = (
            is_daily_quota_message(upstream_detail)
            or cooldown_remaining > SHORT_RATE_LIMIT_COOLDOWN_SECONDS
        )
        if is_daily_quota:
            message = (
                f"All accounts reached daily quota for model '{target_model}'. "
                "Quota resets at 00:00 PST."
            )
        else:
            retry_hint = (
                f"retry after ~{int(cooldown_remaining)}s"
                if cooldown_remaining > 0
                else "retry shortly"
            )
            message = (
                f"Rate limit exceeded (HTTP 429, {retry_hint}): "
                f"{upstream_detail or 'upstream quota exhausted'}"
            )
        logger.warning(
            "模型 %s 所有账号均在冷却中 (cooldown_remaining=%ds, daily_quota=%s)",
            target_model,
            int(cooldown_remaining),
            is_daily_quota,
        )
        raise HTTPException(
            429,
            detail={"message": message, "type": "rate_limit_exceeded"},
        ) from exc

    if (
        isinstance(exc, RequestError)
        and exc.status == 204
        and attempt == 0
        and not has_yielded_data
    ):
        logger.warning("收到上游 204 空响应，立即重试")
        return True

    # 针对 Google 上游偶发且完全随机的 RPC 路由 404 (Ambiguous request for service '' and method '/GenerativeService.*')：
    # 此报错为上游端点偶发抖动，在未产生输出时当场立即重试（严禁切号以防浪费配额，其他 404 严格按原样报错抛出）
    if (
        is_transient_rpc_error(exc)
        and not has_yielded_data
        and attempt < MAX_RETRIES - 1
    ):
        logger.warning(
            "上游 404 路由抖动，立即重试 (%d/%d): %s",
            attempt + 1,
            MAX_RETRIES,
            clean_upstream_error_message(str(exc)),
        )
        return True
    if is_network_class_error(exc):
        from aistudio_api.application.account_rotator import get_network_policy

        policy = get_network_policy()
        try:
            same_retries = max(0, int(str(policy.get("same_account_retries", 2))))
        except (TypeError, ValueError):
            same_retries = 2
        try:
            backoff = max(0.0, float(str(policy.get("retry_backoff_seconds", 0.8))))
        except (TypeError, ValueError):
            backoff = 0.8

        # 第一阶：网络抖动先原地退避重试，不切号、不烧额度
        if not has_yielded_data and attempt < same_retries:
            delay = backoff * (2**attempt)
            _record_request_rotator_event(
                "network", model=target_model, request_ctx=request_ctx
            )
            logger.warning(
                "网络类异常，同账号退避重试 %.1fs (%d/%d): model=%s, %s",
                delay,
                attempt + 1,
                same_retries,
                target_model,
                clean_upstream_error_message(str(exc)) or exc,
            )
            if delay > 0:
                await asyncio.sleep(delay)
            return True

        # 第二阶：仍是网络类失败，轮询到下一个账号（只记网络故障分，不动模型额度）
        _record_request_rotator_event(
            "network", model=target_model, request_ctx=request_ctx
        )
        if not has_yielded_data and attempt < MAX_RETRIES - 1:
            logger.warning(
                "网络类异常连续失败，轮询切换账号 (%d/%d): model=%s, %s",
                attempt + 1,
                MAX_RETRIES,
                target_model,
                exc,
            )
            if await try_switch_account(
                model=target_model, failed_account_id=failed_id
            ):
                return True

        # 到这里说明网络类故障已耗尽预算：不再写 requests/errors 计数，
        # 避免"网络抖动"被算成模型额度消耗（额度口径只认真正的上游调用）。
        status_code, message, _ = classify_gemini_error_payload(exc)
        if status_code < 500:
            status_code = 502
        logger.warning("上游网络类故障（未消耗模型额度）: %s", exc)
        raise HTTPException(
            status_code, detail={"message": message, "type": "upstream_error"}
        ) from exc
    if isinstance(exc, RequestError):
        clean_msg = clean_upstream_error_message(str(exc))
        status_code = exc.status if exc.status > 0 else 500
        error_type = (
            "bad_request"
            if status_code == 400
            else "not_found"
            if status_code == 404
            else "upstream_error"
        )
        logger.warning(
            "上游返回请求错误: status=%d, message=%s", status_code, clean_msg
        )
        raise HTTPException(
            status_code, detail={"message": clean_msg, "type": error_type}
        ) from exc

    if isinstance(exc, AistudioError):
        runtime_state.record(target_model, "errors")
        _record_request_rotator_event(
            "error", model=target_model, request_ctx=request_ctx
        )
        logger.warning("服务端处理异常: %s", exc)
        raise HTTPException(
            500, detail={"message": str(exc), "type": "server_error"}
        ) from exc

    runtime_state.record(target_model, "errors")
    _record_request_rotator_event("error", model=target_model, request_ctx=request_ctx)
    logger.error("请求处理发生未捕获异常: %s", exc)
    logger.debug("异常堆栈详情:", exc_info=True)
    raise HTTPException(
        500, detail={"message": str(exc), "type": "server_error"}
    ) from exc


async def _do_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
) -> GeminiGenerateContentResponse:
    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    total_attempts = MAX_RETRIES + AUTH_403_MAX_RETRIES
    ordinary_attempt = 0

    for attempt in range(total_attempts):
        if ordinary_attempt >= MAX_RETRIES:
            break
        try:
            ensured_ctx = await ensure_active_account(attempt, model=model_path)
        except HTTPException:
            # 池级无可用账号等业务拒绝直接透传，保持原有语义
            raise
        except Exception as bind_exc:
            # 账号绑定/凭据解析/签名进程启动失败：同样归入网络类故障，不消耗模型额度
            last_error = bind_exc
            if await handle_attempt_exception(
                bind_exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=None,
                request_ctx=_request_context_snapshot(client),
            ):
                ordinary_attempt += 1
                auth_manager.current_prepared = None
                auth_manager.pinned_ctx = None
                continue
            raise
        effective_ctx = auth_manager.pinned_ctx or (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        normalized = None
        request_ctx: SessionContext = effective_ctx
        try:
            normalized = normalize_gemini_request(req, model_path)
            logger.info(
                "非流式请求: model=%s, 轮数=%d, 尝试=%d/%d",
                normalized.model,
                len(req.contents),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            prepared = await _prepare_content_request(
                client,
                normalized,
                auth_manager.current_prepared,
                force_recreate_signer=force_recreate,
                ctx=effective_ctx,
            )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            output = await client.generate_content(
                model=normalized.model, prepared=prepared
            )
            auth_manager.current_prepared = None

            final_fr = to_gemini_finish_reason(
                output.candidates[0].finish_reason if output.candidates else None
            )
            if final_fr.upper() in _CLIENT_SUPPRESSED_FINISH_REASONS:
                logger.warning(
                    "上游以 %s 结束（非流式），客户端侧收敛为 STOP", final_fr
                )
                final_fr = "STOP"
            _record_request_rotator_event(
                "success",
                model=normalized.model,
                request_ctx=request_ctx,
                usage=output.usage,
            )
            runtime_state.record(
                normalized.model,
                "success",
                usage=output.usage,
                finish_reason=final_fr,
            )
            pt = output.usage.get("prompt_tokens") if output.usage else 0
            ct = output.usage.get("completion_tokens") if output.usage else 0
            logger.info(
                "非流式完成: model=%s, finish=%s, in=%s, out=%s",
                normalized.model,
                final_fr,
                pt,
                ct,
            )
            cand = output.candidates[0] if output.candidates else None
            return GeminiGenerateContentResponse(
                candidates=[
                    GeminiCandidateResponse(
                        content=GeminiContentResponse(
                            parts=to_gemini_parts(
                                output.text,
                                function_calls=output.function_calls,
                                function_responses=output.function_responses,
                                thinking=output.thinking,
                                images=output.images,
                                reasoning_images=output.reasoning_images,
                                thinking_signature=cand.thinking_signature
                                if cand
                                else "",
                                text_signature=cand.text_signature if cand else "",
                                standalone_signature=(
                                    cand.standalone_signature if cand else ""
                                ),
                            ),
                        ),
                        finishReason=final_fr,
                        index=0,
                    )
                ],
                usageMetadata=to_gemini_usage_metadata(output.usage),
                modelVersion=normalized.model,
                responseId=output.response_id or None,
            )
        except Exception as exc:
            last_error = exc
            if isinstance(exc, AuthError) and not isinstance(
                exc,
                (
                    SessionExpiredError,
                    AccountVerificationRequiredError,
                    AccountRestrictedError,
                ),
            ):
                target_m = normalized.model if normalized else model_path
                if await auth_manager.handle_403(
                    exc, model=target_m, client=client, request_ctx=request_ctx
                ):
                    continue
                raise
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=normalized.model if normalized else None,
                request_ctx=request_ctx,
            ):
                # 403 单独计数，普通失败不能借用认证重试预算。
                ordinary_attempt += 1
                auth_manager.current_prepared = None
                auth_manager.pinned_ctx = None
                continue
            raise

    # 耗尽预算时保留最后一次故障类型，不能统一伪装成配额耗尽。
    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


async def _close_generation_task(
    task: asyncio.Task[GeminiGenerateContentResponse],
) -> None:
    # 响应结束时等待后台任务释放资源，任何清理错误都不能覆盖原响应错误。
    with CancelScope(shield=True):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _RequestStreamingResponse(StreamingResponse):
    """在真实 ASGI 生命周期结束时关闭迭代器和非流式生成任务。"""

    def __init__(
        self,
        content: AsyncGenerator[str | bytes, None],
        *,
        media_type: str,
        generation_task: asyncio.Task[GeminiGenerateContentResponse] | None = None,
    ) -> None:
        super().__init__(
            content,
            media_type=media_type,
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._iterator = content
        self._generation_task = generation_task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 首响应头就断开时，尚未启动的 body iterator 不会执行自身 finally。
            with CancelScope(shield=True):
                try:
                    await self._iterator.aclose()
                finally:
                    if self._generation_task is not None:
                        await _close_generation_task(self._generation_task)


async def handle_gemini_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    *,
    stream: bool,
    flags: EnhancementFlags | None = None,
):
    effective_flags = flags if flags is not None else resolve_flags(model_id=model_path)
    # 兜底：请求一进来就把「当前活跃账号」写入报错上下文，流式首轮失败也能归因到号
    from aistudio_api.infrastructure.utils.attempt_context import set_attempt_account

    _entry_acc = (
        runtime_state.account_service.get_active_account()
        if runtime_state.account_service is not None
        else None
    )
    set_attempt_account(
        account_id=_entry_acc.id if _entry_acc else None,
        email=_entry_acc.email if _entry_acc else None,
        auth_user=_entry_acc.auth_user if _entry_acc else None,
        model=model_path,
    )
    resolved_path = await resolve_model_path(model_path, client)
    req = apply_flags_to_request(req, effective_flags)  # type: ignore[assignment]
    mode = (effective_flags.mode or "").strip().lower()
    output_tool: str | None = None
    if effective_flags.anti_truncation and mode in ("tool_output", "tool"):
        req, output_tool = inject_output_tool(req, effective_flags)
        req = inject_output_instruction(req, effective_flags)
        continue_tool = None
    else:
        req, continue_tool = inject_output_tool(req, effective_flags)
    if stream:
        if effective_flags.fake_stream:
            return _build_gemini_fake_stream(
                client=client,
                req=req,
                model_path=resolved_path,
                flags=effective_flags,
            )
        return _build_gemini_streaming_response(
            client=client,
            req=req,
            model_path=resolved_path,
            flags=effective_flags,
            continue_tool=continue_tool,
            output_tool=output_tool,
        )
    # 启动非流式生成任务并提供防 524 代理超时的保活机制 (NONSTREAM_KEEPALIVE)
    gen_task = asyncio.create_task(
        generate_with_continuation(resolved_path, req, client, effective_flags)
    )
    try:
        # 前 10 秒直接等待结果；绝大多数请求在此期间返回标准对象
        return await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
    except asyncio.CancelledError:
        # shield 不能让已断开的客户端留下后台生成任务。
        await _close_generation_task(gen_task)
        raise
    except TimeoutError:
        logger.info(
            "非流式请求耗时超过 10s，激活 HTTP 换行保活流: model=%s", model_path
        )

        async def keepalive_stream():
            try:
                yield b"\n"
                while not gen_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
                        break
                    except TimeoutError:
                        yield b"\n"
                res = await gen_task
                yield res.model_dump_json(by_alias=True, exclude_none=True).encode(
                    "utf-8"
                )
            except Exception as exc:
                code, msg, status_str = classify_gemini_error_payload(exc)
                err_payload = {
                    "error": {
                        "code": code,
                        "message": msg,
                        "status": status_str,
                    }
                }
                yield json.dumps(err_payload, ensure_ascii=False).encode("utf-8")
            finally:
                await _close_generation_task(gen_task)

        return _RequestStreamingResponse(
            keepalive_stream(),
            media_type="application/json",
            generation_task=gen_task,
        )


def format_sse_event(
    event_type: str,
    text: object,
    *,
    model_version: str | None = None,
    response_id: str | None = None,
    thought_signature: str | None = None,
) -> str | None:
    """Format a single Gemini streaming event into SSE chunk string."""
    if not text:
        return None

    parts: list[dict[str, object]] = []
    if event_type == "body":
        p: dict[str, object] = {"text": str(text)}
        if thought_signature:
            p["thoughtSignature"] = thought_signature
        parts.append(p)
    elif event_type == "thinking":
        p = {"text": str(text), "thought": True}
        if thought_signature:
            p["thoughtSignature"] = thought_signature
        parts.append(p)
    elif event_type == "tool_calls":
        fc_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", function_calls=fc_list)
        ]
    elif event_type == "images":
        img_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", images=img_list)
        ]
    elif event_type == "reasoning_images":
        r_img_list = text if isinstance(text, list) else []
        parts = [
            part.model_dump(mode="json", exclude_none=True)
            for part in to_gemini_parts("", reasoning_images=r_img_list)
        ]
    elif event_type == "thought_signature":
        parts = [{"thoughtSignature": str(text)}]
    else:
        return None

    if (
        thought_signature
        and parts
        and event_type in ("tool_calls", "images", "reasoning_images")
    ):
        existing_signature = parts[0].get("thoughtSignature")
        if not existing_signature:
            parts[0]["thoughtSignature"] = thought_signature
        elif existing_signature != thought_signature:
            # 独立签名不能覆盖工具或图片自己的签名，按原顺序保留独立 Part。
            parts.insert(0, {"thoughtSignature": thought_signature})
    payload: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}]
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_usage(
    final_usage: dict[str, object] | None,
    *,
    finish_reason: str = "STOP",
    model_version: str | None = None,
    response_id: str | None = None,
) -> str:
    """Format final completion usage metadata into SSE chunk string."""
    effective_usage = final_usage or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    usage_dict = to_gemini_usage_metadata(effective_usage).model_dump(
        mode="json", exclude_none=True
    )
    payload: dict[str, object] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": []},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": usage_dict,
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_error(exc: Exception) -> str:
    """Format exception into standard Gemini SSE error chunk."""
    code, msg, status_str = classify_gemini_error_payload(exc)
    return (
        "data: "
        + json.dumps(
            {
                "error": {
                    "code": code,
                    "message": msg,
                    "status": status_str,
                }
            },
            ensure_ascii=False,
        )
        + "\n\n"
    )


def _build_gemini_fake_stream(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    flags: EnhancementFlags,
) -> StreamingResponse:
    """Gemini 原生协议的「假流式」：非流式取全量，再切块按 SSE 推出去。"""
    from aistudio_api.application.enhancements import (
        sleep_seconds_for_chunk,
        split_text_for_stream,
    )

    async def stream_fake():
        from aistudio_api.infrastructure.utils import activity_log
        from aistudio_api.infrastructure.utils.attempt_context import (
            current_attempt_account,
        )

        _fake_acc = current_attempt_account() or {}
        _fake_id = activity_log.begin(
            model=model_path,
            mode="假流式",
            protocol=activity_log.current_protocol(),
            stream=True,
            account_id=_fake_acc.get("account_id"),
            account_email=_fake_acc.get("account_email"),
            auth_user=_fake_acc.get("auth_user"),
        )
        try:
            resp = await generate_with_continuation(
                model_path, req, client, flags, track_activity=False
            )
            target_model = resp.modelVersion or model_path
            response_id = resp.responseId
            text = response_text(resp)
            delay = sleep_seconds_for_chunk(flags)
            for piece in split_text_for_stream(text, flags.chunk_chars):
                chunk = format_sse_event(
                    "body", piece, model_version=target_model, response_id=response_id
                )
                if chunk:
                    yield chunk
                if delay > 0:
                    await asyncio.sleep(delay)
            # 工具调用 / 图片等非文本部件一次性补发
            for candidate in resp.candidates:
                extra = [
                    part
                    for part in candidate.content.parts
                    if part.functionCall is not None or part.inlineData is not None
                ]
                if extra:
                    payload = {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        part.model_dump(mode="json", exclude_none=True)
                                        for part in extra
                                    ],
                                },
                                "index": 0,
                            }
                        ],
                        "modelVersion": target_model,
                    }
                    if response_id:
                        payload["responseId"] = response_id
                    yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            usage = (
                resp.usageMetadata.model_dump(mode="json", exclude_none=True)
                if resp.usageMetadata is not None
                else None
            )
            final_payload: dict[str, object] = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": []},
                        "finishReason": (
                            resp.candidates[0].finishReason
                            if resp.candidates
                            else "STOP"
                        ),
                        "index": 0,
                    }
                ]
            }
            if usage:
                final_payload["usageMetadata"] = usage
            if target_model:
                final_payload["modelVersion"] = target_model
            if response_id:
                final_payload["responseId"] = response_id
            activity_log.finish(
                _fake_id,
                status="ok",
                http_status=200,
                prompt_tokens=resp.usageMetadata.promptTokenCount
                if resp.usageMetadata
                else 0,
                completion_tokens=resp.usageMetadata.candidatesTokenCount
                if resp.usageMetadata
                else 0,
                total_tokens=resp.usageMetadata.totalTokenCount
                if resp.usageMetadata
                else 0,
                model=target_model,
                account_id=_fake_acc.get("account_id"),
                account_email=_fake_acc.get("account_email"),
                auth_user=_fake_acc.get("auth_user"),
            )
            yield "data: " + json.dumps(final_payload, ensure_ascii=False) + "\n\n"
        except Exception as exc:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("假流式(Gemini)生成失败: %s", exc)
            activity_log.finish(
                _fake_id,
                status="error",
                http_status=getattr(exc, "status", None),
                error=f"{type(exc).__name__}: {exc}",
                model=model_path,
            )
            record_error(path=f"/v1beta/models/{model_path}:streamGenerateContent", method="POST", status=502, message=str(exc), code="fake_stream_error", model=model_path, exc=exc, source="gemini_fake_stream")
            yield format_sse_error(exc)

    return _RequestStreamingResponse(
        stream_fake(),
        media_type="text/event-stream",
    )


def _build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    flags: EnhancementFlags | None = None,
    continue_tool: str | None = None,
    output_tool: str | None = None,
) -> StreamingResponse:
    async def stream_with_retries():
        from aistudio_api.infrastructure.utils import activity_log
        from aistudio_api.infrastructure.utils.attempt_context import (
            current_attempt_account,
        )

        _act_acc = current_attempt_account() or {}
        _act_id = activity_log.begin(
            model=model_path,
            mode=("假流式" if (flags and flags.fake_stream) else "流式"),
            protocol=activity_log.current_protocol(),
            stream=True,
            account_id=_act_acc.get("account_id"),
            account_email=_act_acc.get("account_email"),
            auth_user=_act_acc.get("auth_user"),
        )
        _act_usage: dict[str, object] = {}
        _act_status = "ok"
        _act_error: str | None = None
        normalized = None
        request_ctx: SessionContext | None = None
        stream_start_time = time.perf_counter()
        streamed_text_parts: list[str] = []
        output_tool_parts: list[str] = []
        try:
            logger.info(
                "流式请求: model=%s, 轮数=%d",
                model_path,
                len(req.contents),
            )
            final_usage: dict[str, object] | None = None
            final_finish_reason: str = "STOP"
            latest_response_id: str | None = None
            buffered_thought_sig: str | None = None
            stream_completed = False
            continue_requested = False
            last_stream_error: Exception | None = None
            auth_manager = Auth403RetryManager()
            total_attempts = MAX_RETRIES + AUTH_403_MAX_RETRIES
            ordinary_attempt = 0
            for stream_attempt in range(total_attempts):
                if ordinary_attempt >= MAX_RETRIES:
                    break
                has_yielded_data = False
                continue_requested = False
                last_stream_error = None
                final_usage = None
                final_finish_reason = "STOP"
                latest_response_id = None
                buffered_thought_sig = None
                try:
                    ensured_ctx = await ensure_active_account(
                        stream_attempt, model=model_path
                    )
                except HTTPException:
                    raise
                except Exception as bind_exc:
                    # 绑定/签名阶段失败按网络类故障处理，不消耗模型额度
                    last_stream_error = bind_exc
                    if await handle_attempt_exception(
                        bind_exc,
                        attempt=ordinary_attempt,
                        model_path=model_path,
                        normalized_model=None,
                        request_ctx=_request_context_snapshot(client),
                    ):
                        ordinary_attempt += 1
                        auth_manager.current_prepared = None
                        auth_manager.pinned_ctx = None
                        continue
                    raise
                effective_ctx = auth_manager.pinned_ctx or (
                    ensured_ctx
                    if isinstance(ensured_ctx, SessionContext)
                    else _request_context_snapshot(client)
                )
                normalized = normalize_gemini_request(req, model_path)
                request_ctx = effective_ctx
                try:
                    force_recreate = auth_manager.force_recreate_signer
                    auth_manager.force_recreate_signer = False
                    prepared = await _prepare_content_request(
                        client,
                        normalized,
                        auth_manager.current_prepared,
                        force_recreate_signer=force_recreate,
                        ctx=effective_ctx,
                    )
                    request_ctx = prepared.ctx or effective_ctx
                    auth_manager.current_prepared = prepared
                    async with aclosing(
                        client.stream_generate_content(
                            model=normalized.model, prepared=prepared
                        )
                    ) as events:
                        async for event_type, text in events:
                            # 正文工具：把函数调用参数里的正文抽出来，稍后作为正文推送
                            if (
                                event_type == "tool_calls"
                                and output_tool
                                and isinstance(text, list)
                            ):
                                remaining: list[object] = []
                                for call in text:
                                    if (
                                        isinstance(call, dict)
                                        and str(call.get("name") or "") == output_tool
                                    ):
                                        out_piece = args_to_text(call.get("args"))
                                        if out_piece:
                                            output_tool_parts.append(out_piece)
                                    else:
                                        remaining.append(call)
                                if output_tool_parts and not remaining:
                                    logger.info(
                                        "抗截断(工具输出/流式): 收到 %s 参数，累计 %d 字",
                                        output_tool,
                                        sum(len(p) for p in output_tool_parts),
                                    )
                                    continue
                                if not remaining:
                                    continue
                                text = remaining
                            # 内部「继续生成」工具调用不能泄漏给客户端，只作为续写信号
                            if (
                                event_type == "tool_calls"
                                and continue_tool
                                and isinstance(text, list)
                            ):
                                filtered = [
                                    call
                                    for call in text
                                    if not (
                                        isinstance(call, dict)
                                        and str(call.get("name") or "") == continue_tool
                                    )
                                ]
                                if len(filtered) != len(text):
                                    continue_requested = True
                                    logger.info(
                                        "抗截断(工具调用): 流式收到 %s 信号，准备续写",
                                        continue_tool,
                                    )
                                if not filtered:
                                    continue
                                text = filtered
                            if event_type == "usage":
                                final_usage = text if isinstance(text, dict) else None
                            elif event_type == "finish_reason":
                                if text not in (None, 0, 22):
                                    final_finish_reason = (
                                        to_gemini_finish_reason(text)
                                        if isinstance(text, int)
                                        else str(text)
                                    )
                            elif event_type == "response_id":
                                latest_response_id = str(text)
                            elif event_type == "thought_signature":
                                if buffered_thought_sig:
                                    # 连续的独立签名按到达顺序输出，不能互相覆盖。
                                    chunk = format_sse_event(
                                        "thought_signature",
                                        buffered_thought_sig,
                                        model_version=normalized.model,
                                        response_id=latest_response_id,
                                    )
                                    if chunk:
                                        has_yielded_data = True
                                        yield chunk
                                buffered_thought_sig = str(text)
                            elif event_type == "done":
                                continue
                            else:
                                chunk = format_sse_event(
                                    event_type,
                                    text,
                                    model_version=normalized.model,
                                    response_id=latest_response_id,
                                    thought_signature=buffered_thought_sig,
                                )
                                if chunk:
                                    buffered_thought_sig = None
                                    if not has_yielded_data:
                                        ttft_ms = (
                                            time.perf_counter() - stream_start_time
                                        ) * 1000
                                        logger.info(
                                            "流式首包到达: model=%s, ttft=%.1fms",
                                            normalized.model,
                                            ttft_ms,
                                        )
                                    if event_type == "body" and isinstance(text, str):
                                        streamed_text_parts.append(text)
                                    has_yielded_data = True
                                    yield chunk
                    if buffered_thought_sig:
                        chunk = format_sse_event(
                            "thought_signature",
                            buffered_thought_sig,
                            model_version=normalized.model,
                            response_id=latest_response_id,
                        )
                        buffered_thought_sig = None
                        if chunk:
                            has_yielded_data = True
                            yield chunk
                    auth_manager.current_prepared = None
                    stream_completed = True
                    break
                except Exception as exc:
                    last_stream_error = exc
                    if (
                        isinstance(exc, AuthError)
                        and not isinstance(
                            exc,
                            (
                                SessionExpiredError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                            ),
                        )
                        and not has_yielded_data
                    ):
                        target_m = normalized.model if normalized else model_path
                        if await auth_manager.handle_403(
                            exc,
                            model=target_m,
                            client=client,
                            request_ctx=request_ctx,
                            has_yielded_data=has_yielded_data,
                        ):
                            continue
                        raise
                    if await handle_attempt_exception(
                        exc,
                        attempt=ordinary_attempt,
                        model_path=model_path,
                        normalized_model=normalized.model if normalized else None,
                        request_ctx=request_ctx,
                        has_yielded_data=has_yielded_data,
                    ):
                        ordinary_attempt += 1
                        auth_manager.current_prepared = None
                        auth_manager.pinned_ctx = None
                        continue
                    raise

            if not stream_completed and last_stream_error is not None:
                raise last_stream_error
            target_model = normalized.model if normalized else model_path

            # 抗截断（工具输出模式）：正文已经在函数参数里拿到，直接补发正文，不再续写
            if output_tool and output_tool_parts:
                merged_output = "".join(output_tool_parts)
                chunk = format_sse_event(
                    "body",
                    merged_output,
                    model_version=target_model,
                    response_id=latest_response_id,
                )
                if chunk:
                    streamed_text_parts.append(merged_output)
                    yield chunk
                final_finish_reason = "STOP"
                logger.info(
                    "抗截断(工具输出): 正文取自 %s 参数，长度=%d",
                    output_tool,
                    len(merged_output),
                )

            # 上游零正文（安全拦截 / 空候选 / 首包后立刻结束）：先用非流式补一次真实内容，
            # 补不到就给一句兜底提示，最后统一把 SAFETY 一类 finishReason 收敛成 STOP。
            # 注意：抗截断工具输出模式下的正文在上一段才补发，不能在这里误判为空响应。
            if not has_yielded_data and not (output_tool and output_tool_parts):
                recovered_text = ""
                try:
                    recovered_resp = await _do_generate_content(model_path, req, client)
                except Exception as rec_exc:
                    logger.warning(
                        "流式空响应补偿失败: model=%s, error=%s", model_path, rec_exc
                    )
                    recovered_resp = None
                if recovered_resp is not None:
                    recovered_text = response_visible_text(recovered_resp)
                    if recovered_resp.usageMetadata is not None:
                        final_usage = _accumulate_usage(
                            final_usage, recovered_resp.usageMetadata
                        )
                if recovered_text:
                    chunk = format_sse_event(
                        "body",
                        recovered_text,
                        model_version=target_model,
                        response_id=latest_response_id,
                    )
                    if chunk:
                        streamed_text_parts.append(recovered_text)
                        yield chunk
                    logger.info(
                        "流式空响应补偿成功: model=%s, 字符=%d",
                        target_model,
                        len(recovered_text),
                    )
                else:
                    chunk = format_sse_event(
                        "body",
                        EMPTY_RESPONSE_FALLBACK_TEXT,
                        model_version=target_model,
                        response_id=latest_response_id,
                    )
                    if chunk:
                        streamed_text_parts.append(EMPTY_RESPONSE_FALLBACK_TEXT)
                        yield chunk
                    logger.warning(
                        "流式多次空响应，返回兜底提示: model=%s, finish=%s",
                        target_model,
                        final_finish_reason,
                    )
                final_finish_reason = "STOP"
                has_yielded_data = True

            # 抗截断：流式被上游截断、或模型主动调用了「继续生成」工具后，用非流式补齐继续以 SSE 推送
            # 优先级：工具输出（已在上面处理，不再续写）> 工具调用续写（需签名）> 文本「继续」
            continuation_rounds = 0
            if (
                stream_completed
                and flags is not None
                and flags.anti_truncation
                and int(flags.max_rounds) > 0
                and not (output_tool and output_tool_parts)
                and (continue_requested or "MAX_TOKENS" in final_finish_reason.upper())
            ):
                from aistudio_api.api.schemas import GeminiContent, GeminiPart

                partial_text = "".join(streamed_text_parts)
                working_req = req
                contents = list(working_req.contents)
                continue_sig: str | None = None
                for _round in range(int(flags.max_rounds)):
                    # 流式已经把文本推给客户端了，不能再「重跑更长的版本」，
                    # 所以这里一律走追加历史的续写：优先工具循环，其次文本「继续」。
                    if continue_tool and continue_sig:
                        model_turn, user_turn = build_continue_turns(
                            partial_text, continue_tool, continue_sig
                        )
                        contents = [*list(contents), model_turn, user_turn]
                        cont_req = working_req.model_copy(
                            update={"contents": list(contents)}
                        )
                        logger.info(
                            "流式抗截断(工具调用): 第 %d 轮续写，已获 %d 字",
                            _round + 1,
                            len(partial_text),
                        )
                    else:
                        contents = [
                            *list(contents),
                            GeminiContent(
                                role="model", parts=[GeminiPart(text=partial_text)]
                            ),
                            GeminiContent(
                                role="user",
                                parts=[GeminiPart(text=flags.continue_prompt)],
                            ),
                        ]
                        cont_req = working_req.model_copy(
                            update={"contents": list(contents)}
                        )
                        logger.info(
                            "流式抗截断(文本): 第 %d 轮续写，已获 %d 字",
                            _round + 1,
                            len(partial_text),
                        )
                    try:
                        cont_resp = await _do_generate_content(
                            model_path, cont_req, client
                        )
                    except Exception as cont_exc:
                        logger.warning("抗截断续写失败，先返回已获得内容: %s", cont_exc)
                        break
                    chunk_text = response_visible_text(cont_resp)
                    cont_finish = _response_finish(cont_resp)
                    if chunk_text:
                        partial_text += chunk_text
                        chunk = format_sse_event(
                            "body",
                            chunk_text,
                            model_version=target_model,
                            response_id=latest_response_id,
                        )
                        if chunk:
                            yield chunk
                    if cont_resp.usageMetadata is not None:
                        final_usage = _accumulate_usage(
                            final_usage, cont_resp.usageMetadata
                        )
                    continuation_rounds += 1
                    continue_requested = response_continue_called(
                        cont_resp, continue_tool
                    )
                    latest_sig = response_continue_signature(cont_resp, continue_tool)
                    if latest_sig:
                        continue_sig = latest_sig
                    if not continue_requested:
                        if cont_finish != "MAX_TOKENS":
                            final_finish_reason = to_gemini_finish_reason(cont_finish)
                            break
                        # 仍被截断且模型未再调用工具：交给下一轮按「放大预算/文本续写」处理
                        continue_requested = False
                if continuation_rounds:
                    logger.info(
                        "流式抗截断完成: 续写=%d 轮, 总字符=%d, finish=%s",
                        continuation_rounds,
                        len(partial_text),
                        final_finish_reason,
                    )

            if str(final_finish_reason).upper() in _CLIENT_SUPPRESSED_FINISH_REASONS:
                # 内容已经补发（或已走兜底提示），再把安全中止原因透给客户端只会
                # 让客户端把整轮对话判成失败，这里统一收敛成 STOP。
                logger.warning(
                    "上游以 %s 结束且正文已补偿，客户端侧收敛为 STOP", final_finish_reason
                )
                final_finish_reason = "STOP"

            _record_request_rotator_event(
                "success",
                model=target_model,
                request_ctx=request_ctx,
                usage=final_usage,
            )
            if normalized is not None:
                runtime_state.record(
                    normalized.model,
                    "success",
                    usage=final_usage,
                    finish_reason=final_finish_reason,
                )
            elapsed_total_ms = (time.perf_counter() - stream_start_time) * 1000
            pt = final_usage.get("prompt_tokens") if final_usage else 0
            ct = final_usage.get("completion_tokens") if final_usage else 0
            logger.info(
                "流式完成: model=%s, 耗时=%.1fms, finish=%s, in=%s, out=%s",
                target_model,
                elapsed_total_ms,
                final_finish_reason,
                pt,
                ct,
            )
            activity_log.finish(
                _act_id,
                status="ok",
                http_status=200,
                prompt_tokens=int(str(final_usage.get("prompt_tokens") or 0))
                if final_usage
                else 0,
                completion_tokens=int(str(final_usage.get("completion_tokens") or 0))
                if final_usage
                else 0,
                total_tokens=int(str(final_usage.get("total_tokens") or 0))
                if final_usage
                else 0,
                model=target_model,
                account_id=_act_acc.get("account_id"),
                account_email=_act_acc.get("account_email"),
                auth_user=_act_acc.get("auth_user"),
            )
            yield format_sse_usage(
                final_usage,
                finish_reason=final_finish_reason,
                model_version=target_model,
                response_id=latest_response_id,
            )
        except Exception as exc:
            from aistudio_api.infrastructure.utils.error_log import record_error

            logger.warning("流式生成异常: model=%s, error=%s", model_path, exc)
            activity_log.finish(
                _act_id,
                status="error",
                http_status=getattr(exc, "status", None),
                error=f"{type(exc).__name__}: {exc}",
                model=model_path,
            )
            record_error(path=f"/v1beta/models/{model_path}:streamGenerateContent", method="POST", status=502, message=str(exc), code="stream_error", model=model_path, exc=exc, source="gemini_stream")
            yield format_sse_error(exc)

    return _RequestStreamingResponse(
        stream_with_retries(),
        media_type="text/event-stream",
    )


async def handle_gemini_decisions(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient,
) -> GeminiCreateDecisionResponse:
    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    total_attempts = MAX_RETRIES + AUTH_403_MAX_RETRIES
    ordinary_attempt = 0
    raw_model = req.model or "gemini-decision-1"
    norm_model = raw_model if raw_model.startswith("models/") else f"models/{raw_model}"
    questions_dict: dict[str, dict[str, object]] = {
        key: val.model_dump(mode="json", exclude_none=True)
        for key, val in req.questions.items()
    }

    for attempt in range(total_attempts):
        if ordinary_attempt >= MAX_RETRIES:
            break
        ensured_ctx = await ensure_active_account(attempt, model=norm_model)
        effective_ctx = auth_manager.pinned_ctx or (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        request_ctx: SessionContext = effective_ctx
        try:
            logger.info(
                "Decisions 请求: model=%s, questions=%d, 尝试=%d/%d",
                norm_model,
                len(questions_dict),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            prepared = auth_manager.current_prepared
            if (
                prepared is not None
                and not force_recreate
                and not _is_prepared_binding_current(prepared)
            ):
                # 与生成接口一致，切号、禁用或凭据更新后不能重放缓存签名。
                prepared = None
            if prepared is None or force_recreate:
                if (
                    isinstance(effective_ctx, SessionContext)
                    and effective_ctx.auth_file
                ):
                    prepared = await client.prepare_decision_request(
                        model=norm_model,
                        raw_input=req.input,
                        questions=questions_dict,
                        temperature=req.temperature,
                        force_recreate_signer=force_recreate,
                        ctx=effective_ctx,
                    )
                else:
                    prepared = await client.prepare_decision_request(
                        model=norm_model,
                        raw_input=req.input,
                        questions=questions_dict,
                        temperature=req.temperature,
                        force_recreate_signer=force_recreate,
                    )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            result = await client.create_decision(
                model=norm_model,
                prepared=prepared,
            )
            auth_manager.current_prepared = None

            raw_usage = result.get("usage")
            usage_map = raw_usage if isinstance(raw_usage, dict) else {}
            prompt_tokens = int(str(usage_map.get("total_input_tokens") or 0))
            total_tokens = int(str(usage_map.get("total_tokens") or prompt_tokens))
            rotator_usage: dict[str, object] = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 0,
                "total_tokens": total_tokens,
            }
            _record_request_rotator_event(
                "success",
                model=norm_model,
                request_ctx=request_ctx,
                usage=rotator_usage,
            )
            runtime_state.record(
                norm_model,
                "success",
                usage=rotator_usage,
                finish_reason="STOP",
            )
            raw_answers = result.get("answers")
            answers = raw_answers if isinstance(raw_answers, dict) else {}
            raw_mods = usage_map.get("input_tokens_by_modality")
            modalities = [
                GeminiDecisionModalityUsage(
                    modality=str(item.get("modality") or "text"),
                    tokens=int(str(item.get("tokens") or 0)),
                )
                for item in (raw_mods if isinstance(raw_mods, list) else [])
                if isinstance(item, dict)
            ]
            return GeminiCreateDecisionResponse(
                answers=answers,
                usage=GeminiDecisionUsageResponse(
                    total_input_tokens=prompt_tokens,
                    input_tokens_by_modality=modalities,
                    total_output_tokens=0,
                    total_tokens=total_tokens,
                ),
            )
        except Exception as exc:
            last_error = exc
            if isinstance(exc, AuthError) and not isinstance(
                exc,
                (
                    SessionExpiredError,
                    AccountVerificationRequiredError,
                    AccountRestrictedError,
                ),
            ):
                if await auth_manager.handle_403(
                    exc, model=norm_model, client=client, request_ctx=request_ctx
                ):
                    continue
                raise
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=norm_model,
                normalized_model=norm_model,
                request_ctx=request_ctx,
            ):
                ordinary_attempt += 1
                auth_manager.current_prepared = None
                auth_manager.pinned_ctx = None
                continue
            raise

    # 普通预算耗尽后保留实际故障，不能将会话失效或传输失败改报日配额。
    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


async def handle_gemini_count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient,
) -> GeminiCountTokensResponse:
    if req.generateContentRequest is not None:
        effective_req = req.generateContentRequest
    elif req.contents is not None:
        effective_req = GeminiGenerateContentRequest(
            contents=req.contents,
            systemInstruction=req.systemInstruction,
            tools=req.tools,
        )
    else:
        raise HTTPException(
            400,
            detail={
                "message": "contents or generateContentRequest is required",
                "type": "bad_request",
            },
        )

    if (
        effective_req.systemInstruction is not None
        and effective_req.systemInstruction.parts
    ) or effective_req.tools:
        # 当前计数 RPC 只承载 contents，拒绝静默丢弃会影响计数的字段。
        raise HTTPException(
            400,
            detail={
                "message": "countTokens currently supports contents only; systemInstruction and tools are not supported.",
                "type": "bad_request",
            },
        )

    normalized = normalize_gemini_request(effective_req, model_path)
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES):
        ensured_ctx = await ensure_active_account(attempt, model=normalized.model)
        # 在请求进入客户端前绑定实际账号，失败时不读取已切换的全局会话。
        request_ctx = (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else _request_context_snapshot(client)
        )
        try:
            if isinstance(ensured_ctx, SessionContext):
                res = await client.count_tokens(
                    model=normalized.model,
                    contents=normalized.contents,
                    ctx=ensured_ctx,
                )
            else:
                res = await client.count_tokens(
                    model=normalized.model,
                    contents=normalized.contents,
                )
            raw_cached = res.get("cachedContentTokenCount")
            cached_count = (
                int(str(raw_cached))
                if raw_cached is not None and not isinstance(raw_cached, bool)
                else None
            )
            raw_details = res.get("promptTokensDetails")
            details = (
                [d for d in raw_details if isinstance(d, dict)]
                if isinstance(raw_details, list)
                else None
            )
            return GeminiCountTokensResponse(
                totalTokens=int(str(res.get("totalTokens") or 0)),
                cachedContentTokenCount=cached_count,
                promptTokensDetails=details,
            )
        except Exception as exc:
            last_error = exc
            if await handle_attempt_exception(
                exc,
                attempt=attempt,
                model_path=model_path,
                normalized_model=normalized.model,
                request_ctx=request_ctx,
            ):
                continue
            raise

    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error
