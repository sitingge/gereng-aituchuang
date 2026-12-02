"""System and metadata routes."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING

import yaml
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.api.response_models import (
    HealthResponse,
    ModelStatsResponse,
    StatsResponse,
    StatsTotalsResponse,
)
from aistudio_api.infrastructure.gateway.model_defaults import (
    _resolve_config_path,
    invalidate_config_cache,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

public_router = APIRouter()
protected_router = APIRouter()


def health_response() -> HealthResponse:
    return HealthResponse(status="ok")


def stats_response() -> StatsResponse:
    from aistudio_api.api.response_models import AccountBreakdownItem
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )

    stats = dict(runtime_state.model_stats)
    rotator = runtime_state.rotator
    account_svc = runtime_state.account_service
    accounts_list = account_svc.list_accounts() if account_svc else []

    totals = StatsTotalsResponse(
        requests=sum(s.requests for s in stats.values()),
        success=sum(s.success for s in stats.values()),
        rate_limited=sum(s.rate_limited for s in stats.values()),
        errors=sum(s.errors for s in stats.values()),
        prompt_tokens=sum(s.prompt_tokens for s in stats.values()),
        completion_tokens=sum(s.completion_tokens for s in stats.values()),
        reasoning_tokens=sum(s.reasoning_tokens for s in stats.values()),
        cached_tokens=sum(s.cached_tokens for s in stats.values()),
        total_tokens=sum(s.total_tokens for s in stats.values()),
    )

    models = {}
    for name, s in stats.items():
        clean_m = name.removeprefix("models/").lower()
        breakdown: list[AccountBreakdownItem] = []

        if rotator:
            from aistudio_api.application.account_rotator import get_pacific_date_key

            current_la = get_pacific_date_key()
            for acc in accounts_list:
                st = rotator.get_account_stats(acc.id)
                if st:
                    st._check_date_reset(current_la)
                    if clean_m in st.daily_models:
                        m_daily = st.daily_models[clean_m]
                        limits = resolve_tier_quota_limits(acc.tier, clean_m)
                        quota = limits.daily_limit
                        token_quota = limits.daily_token_limit
                        req_pct = round((m_daily.requests / max(1, quota)) * 100, 1)
                        tok_pct = (
                            round((m_daily.total_tokens / token_quota) * 100, 1)
                            if token_quota and token_quota > 0
                            else 0.0
                        )
                        used_pct = max(req_pct, tok_pct)
                        cd_rem = (
                            max(0, int(m_daily.cooldown_until - time.time()))
                            if m_daily.cooldown_until > time.time()
                            else 0
                        )
                        breakdown.append(
                            AccountBreakdownItem(
                                account_id=acc.id,
                                name=acc.name,
                                auth_user=acc.auth_user,
                                email=acc.email,
                                tier=acc.tier,
                                group=acc.group,
                                enabled=acc.enabled,
                                today_requests=m_daily.requests,
                                today_success=m_daily.success,
                                today_rate_limited=m_daily.rate_limited,
                                today_tokens=m_daily.total_tokens,
                                today_reasoning_tokens=m_daily.reasoning_tokens,
                                configured_quota=quota,
                                configured_token_quota=token_quota,
                                quota_used_percent=used_pct,
                                token_quota_used_percent=tok_pct,
                                is_available=acc.enabled
                                and cd_rem == 0
                                and not st.session_expired,
                                cooldown_remaining=cd_rem,
                            )
                        )

        models[name] = ModelStatsResponse(
            requests=s.requests,
            success=s.success,
            rate_limited=s.rate_limited,
            errors=s.errors,
            prompt_tokens=s.prompt_tokens,
            completion_tokens=s.completion_tokens,
            reasoning_tokens=s.reasoning_tokens,
            cached_tokens=s.cached_tokens,
            total_tokens=s.total_tokens,
            finish_reasons=dict(s.finish_reasons),
            last_used=s.last_used,
            account_breakdown=breakdown,
        )
    return StatsResponse(models=models, totals=totals)


@public_router.get("/health", response_model=HealthResponse)
async def health():
    return health_response()


@protected_router.get("/stats", response_model=StatsResponse)
async def stats():
    return stats_response()


# ========== 调度与配额管理 API ==========


class ClearCooldownRequest(BaseModel):
    account_id: str | None = None
    model: str | None = None


@protected_router.get("/rotation")
async def get_rotation_status(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取账号黏性调度与配额状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        return {
            "enabled": False,
            "mode": "sticky",
            "message": "调度器未初始化",
            "accounts": {},
        }

    return {
        "enabled": True,
        "mode": "sticky",
        "accounts": rotator.get_all_stats(),
    }


@protected_router.post("/rotation/clear-cooldown")
async def clear_cooldown(
    req: ClearCooldownRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """清除指定账号或全局的 429 锁定状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    if req.account_id:
        rotator.clear_cooldown(req.account_id, model=req.model, reset_network=True)
    else:
        rotator.clear_all_cooldowns(reset_network=True)
    logger.info(
        "已清除冷却状态: 账号=%s, 模型=%s",
        req.account_id or "全部",
        req.model or "全部",
    )

    return {"ok": True, "accounts": rotator.get_all_stats()}


@protected_router.post("/rotation/cleanup-ghosts")
async def cleanup_ghosts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """主动对齐并彻底清除已删除账号在调度器中残留的幽灵状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    cleaned_ids = rotator.cleanup_ghost_accounts()
    return {
        "ok": True,
        "cleaned_count": len(cleaned_ids),
        "cleaned_ids": cleaned_ids,
        "accounts": rotator.get_all_stats(),
    }


@protected_router.get("/rotation/accounts")
async def get_rotation_accounts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, dict[str, object]]:
    """获取所有账号的调度与配额统计。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    return rotator.get_all_stats()


@protected_router.post("/rotation/next")
async def force_next_account(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """强制切换到下一个可用账号。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    next_account = await rotator.get_next_account()
    if next_account is None:
        raise HTTPException(404, detail="没有可用的账号")

    account_service = runtime_state.account_service
    client = runtime_state.client

    if account_service is None or client is None or client.session is None:
        raise HTTPException(503, detail="服务未就绪")

    result = await account_service.activate_account(
        next_account.id,
        client.session,
    )

    if result is None:
        raise HTTPException(500, detail="切换失败")

    logger.info("手动切换至下一账号: id=%s, name=%s", result.id, result.name)
    return {
        "ok": True,
        "account": {
            "id": result.id,
            "name": result.name,
            "email": result.email,
        },
    }


# ========== 系统与模型配置 API ==========


class ConfigYamlUpdateRequest(BaseModel):
    yaml_content: str


@protected_router.get("/config")
async def get_system_config() -> dict[str, object]:
    """获取系统运行配置与 config.yaml 内容。"""
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
    )

    config_yaml_path = _resolve_config_path(None)
    yaml_content = ""
    if config_yaml_path.exists():
        with contextlib.suppress(Exception):
            yaml_content = config_yaml_path.read_text(encoding="utf-8")
    from aistudio_api.infrastructure.waa.daemon import (
        get_signer_process,
        is_signer_binary_ready,
    )

    signer_proc = get_signer_process()
    return {
        "port": settings.port,
        "signer_mode": "local_ipc",
        "signer_ready": is_signer_binary_ready(),
        "signer_running": signer_proc.is_running,
        "proxy_configured": bool(settings.proxy_url),
        "auth_enabled": settings.auth_enabled,
        "yaml_content": yaml_content,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


@protected_router.get("/config/defaults")
async def get_system_config_defaults() -> dict[str, object]:
    """获取系统内置推荐默认配置（订阅额度、付费准入规则、调度策略、模型规则）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_default_config_sections,
    )

    return get_default_config_sections()


@protected_router.put("/config/yaml")
async def update_config_yaml(req: ConfigYamlUpdateRequest) -> dict[str, object]:
    """更新 config.yaml 文件内容并热重载默认配置。"""

    try:
        parsed = yaml.safe_load(req.yaml_content)
        if parsed is not None and not isinstance(parsed, dict):
            raise HTTPException(400, detail="YAML 顶层必须为字典结构")
    except yaml.YAMLError as e:
        raise HTTPException(400, detail=f"YAML 语法格式错误: {e}") from e
    if isinstance(parsed, dict):
        from aistudio_api.infrastructure.gateway.model_defaults import (
            validate_config_sections,
        )

        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e
    config_yaml_path = _resolve_config_path(None)
    try:
        config_yaml_path.write_text(req.yaml_content, encoding="utf-8")
        invalidate_config_cache()

        if isinstance(parsed, dict):
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_logging_settings,
            )
            from aistudio_api.infrastructure.utils.logger import (
                set_dump_dir,
                set_dump_requests,
                set_dump_to_file,
                set_log_level,
            )

            log_cfg = get_configured_logging_settings()
            raw_logging = (
                parsed["logging"] if isinstance(parsed.get("logging"), dict) else {}
            )
            set_log_level(str(log_cfg.get("level", "INFO")))
            set_dump_requests(
                bool(raw_logging["dump_requests"])
                if "dump_requests" in raw_logging
                else None
            )
            set_dump_to_file(
                bool(raw_logging["dump_to_file"])
                if "dump_to_file" in raw_logging
                else None
            )
            set_dump_dir(
                str(raw_logging["dump_dir"]) if "dump_dir" in raw_logging else None
            )
        logger.info("已更新并重载 config.yaml")
        return {"ok": True, "message": "配置已保存并重载"}
    except Exception as e:
        raise HTTPException(500, detail=f"写入配置文件失败: {e}") from e


class LoggingConfigRequest(BaseModel):
    level: str | None = None
    dump_requests: bool | None = None
    dump_to_file: bool | None = None
    dump_dir: str | None = None


@protected_router.put("/config/logging")
async def update_logging_config(req: LoggingConfigRequest) -> dict[str, object]:
    """更新系统日志级别与请求转储配置，并持久化到 config.yaml。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_logging_settings,
    )
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
        set_dump_dir,
        set_dump_requests,
        set_dump_to_file,
        set_log_level,
    )

    if req.level is not None:
        set_log_level(req.level)
    if req.dump_requests is not None:
        set_dump_requests(req.dump_requests)
    if req.dump_to_file is not None:
        set_dump_to_file(req.dump_to_file)
    if req.dump_dir is not None:
        set_dump_dir(req.dump_dir)

    update_configured_logging_settings(
        level=req.level,
        dump_requests=req.dump_requests,
        dump_to_file=req.dump_to_file,
        dump_dir=req.dump_dir,
    )
    logger.info(
        "日志配置已更新: 级别=%s, 请求转储=%s, 文件转储=%s, 目录=%s",
        get_log_level(),
        is_dump_requests_enabled(),
        is_dump_to_file_enabled(),
        get_dump_dir(),
    )
    return {
        "ok": True,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


# ========== API Key 备注与密钥管理 ==========


class ApiKeyItemModel(BaseModel):
    name: str = "API Key"
    key: str = ""
    created_at: str | None = None


class CreateApiKeyRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None


class UpdateApiKeyRequest(BaseModel):
    name: str


@protected_router.get("/api-keys", response_model=list[ApiKeyItemModel])
async def list_api_keys() -> list[ApiKeyItemModel]:
    """获取 config.yaml 中配置的 API Keys 列表。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
    )

    items = get_configured_api_key_items()
    return [
        ApiKeyItemModel(
            name=item.get("name") or "API Key",
            key=item.get("key") or "",
            created_at=item.get("created_at") or None,
        )
        for item in items
    ]


@protected_router.post("/api-keys", response_model=ApiKeyItemModel)
async def create_api_key(req: CreateApiKeyRequest) -> ApiKeyItemModel:
    """在 config.yaml 中添加新的 API Key。"""
    import secrets
    from datetime import UTC, datetime

    new_key = (
        req.key.strip()
        if req.key and req.key.strip()
        else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    name = req.name.strip() if req.name.strip() else "API Key"

    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        parsed = {}

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            if isinstance(item, dict):
                new_list.append(
                    {
                        "name": str(item.get("name") or "API Key"),
                        "key": str(item.get("key") or ""),
                        "created_at": str(item.get("created_at") or ""),
                    }
                )
            elif isinstance(item, str) and item.strip():
                new_list.append(
                    {"name": "API Key", "key": item.strip(), "created_at": ""}
                )

    new_list.append({"name": name, "key": new_key, "created_at": created_at})
    parsed["api_keys"] = new_list

    config_path.write_text(
        yaml.dump(parsed, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    invalidate_config_cache()

    logger.info("创建 API Key: 备注=%s, 前缀=%s", name, new_key[:8] + "...")
    return ApiKeyItemModel(name=name, key=new_key, created_at=created_at)


@protected_router.delete("/api-keys/{key_value:path}")
async def delete_api_key(key_value: str) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key。"""

    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        raise HTTPException(404, detail="未找到 API Key")

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    found = False
    if isinstance(raw_keys, list):
        for item in raw_keys:
            item_key = str(item.get("key") if isinstance(item, dict) else item).strip()
            if item_key == key_value:
                found = True
                continue
            if isinstance(item, dict):
                new_list.append(
                    {
                        "name": str(item.get("name") or "API Key"),
                        "key": item_key,
                        "created_at": str(item.get("created_at") or ""),
                    }
                )
            elif item_key:
                new_list.append({"name": "API Key", "key": item_key, "created_at": ""})

    if not found:
        raise HTTPException(404, detail="未找到该 API Key")

    parsed["api_keys"] = new_list
    config_path.write_text(
        yaml.dump(parsed, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    invalidate_config_cache()

    logger.info("删除 API Key: 前缀=%s", key_value[:8] + "...")
    return {"ok": True}


@protected_router.put("/api-keys/{key_value:path}", response_model=ApiKeyItemModel)
async def update_api_key_name(
    key_value: str, req: UpdateApiKeyRequest
) -> ApiKeyItemModel:
    """在 config.yaml 中更新指定 API Key 的备注名。"""

    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        raise HTTPException(404, detail="未找到 API Key")

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    updated_item: ApiKeyItemModel | None = None
    new_name = req.name.strip() if req.name.strip() else "API Key"

    if isinstance(raw_keys, list):
        for item in raw_keys:
            item_key = str(item.get("key") if isinstance(item, dict) else item).strip()
            created = str(item.get("created_at") if isinstance(item, dict) else "")
            if item_key == key_value:
                updated_item = ApiKeyItemModel(
                    name=new_name, key=item_key, created_at=created or None
                )
                new_list.append(
                    {"name": new_name, "key": item_key, "created_at": created}
                )
            else:
                name_val = str(
                    item.get("name") if isinstance(item, dict) else "API Key"
                )
                new_list.append(
                    {"name": name_val, "key": item_key, "created_at": created}
                )

    if not updated_item:
        raise HTTPException(404, detail="未找到该 API Key")

    parsed["api_keys"] = new_list
    config_path.write_text(
        yaml.dump(parsed, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    invalidate_config_cache()
    logger.info("更新 API Key 备注: 前缀=%s, 备注=%s", key_value[:8] + "...", new_name)

    return updated_item


# ========== 号池（账号池）与额度刷新管理 API ==========


class QuotaResetUpdateRequest(BaseModel):
    timezone: str | None = None
    hour: int | None = None
    minute: int | None = None


class PoolBulkRequest(BaseModel):
    action: str
    account_ids: list[str] = []
    model: str | None = None


class PoolImportRequest(BaseModel):
    content: str
    name_prefix: str = "Google Account"
    group: str = "default"
    verify: bool = True  # 导入时顺便探活，直接告诉这套 Cookie 还能不能用
    dedupe: bool = True  # 同一登录会话只更新 Cookie，不重复建号（浏览器扩展定时推送时必需）


def _extract_json_blocks(text: str) -> list[str]:
    """从任意文本中扫描出所有顶层 JSON 值（字符串感知的括号配对）。"""
    blocks: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        start = i
        depth = 0
        in_str = False
        escaped = False
        while i < n:
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    depth += 1
                elif ch in "}]":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
            i += 1
        blocks.append(text[start:i])
    return blocks


def split_cookie_blocks(text: str) -> list[str]:
    """把用户粘贴的文本拆成若干个独立 Cookie 块。

    支持：
    1. 单个 Cookie-Editor JSON 数组 / storage_state 对象；
    2. ``{"accounts": [...]}`` 或 ``[{"cookies": ...}]`` 形式的凭据包；
    3. 多段 Cookie 直接首尾相接（比 ${...}{...}）粘贴；
    4. 用 ``###`` / ``---`` / ``===`` 或空行分隔的多段文本。
    """
    import json
    import re

    raw = (text or "").strip()
    if not raw:
        return []

    with contextlib.suppress(Exception):
        parsed = json.loads(raw)
        if (
            isinstance(parsed, list)
            and parsed
            and all(isinstance(x, dict) for x in parsed)
        ):
            if any("cookies" in x for x in parsed):
                blocks: list[str] = []
                for item in parsed:
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            # 普通 Cookie-Editor 导出：整段就是一个账号
            return [raw]
        if isinstance(parsed, dict):
            if isinstance(parsed.get("accounts"), list):
                blocks = []
                for item in parsed["accounts"]:
                    if not isinstance(item, dict):
                        continue
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            return [raw]

    separated = re.split(r"\n\s*(?:#{3,}|={3,}|[-*]{3,})\s*\n", raw)
    chunks = [c.strip() for c in separated if c.strip()]
    if len(chunks) > 1:
        return chunks

    json_blocks = _extract_json_blocks(raw)
    if len(json_blocks) >= 2 and sum(len(b) for b in json_blocks) >= len(raw) * 0.8:
        expanded: list[str] = []
        for block in json_blocks:
            handled = False
            with contextlib.suppress(Exception):
                sub = json.loads(block)
                if (
                    isinstance(sub, list)
                    and sub
                    and all(isinstance(x, dict) for x in sub)
                    and any("cookies" in x for x in sub)
                ):
                    handled = True
                    for item in sub:
                        cookie_val = item.get("cookies")
                        if isinstance(cookie_val, str):
                            expanded.append(cookie_val)
                        elif cookie_val is not None:
                            expanded.append(json.dumps(cookie_val, ensure_ascii=False))
            if not handled:
                expanded.append(block)
        return expanded

    by_blank = [c.strip() for c in re.split(r"\n\s*\n", raw) if c.strip()]
    if len(by_blank) > 1:
        return by_blank
    return [raw]


@protected_router.get("/pool/overview")
async def pool_overview(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池总览：账号规模、可用性分布、各模型冷却压力、额度刷新时刻与协议入口。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.application.account_rotator import (
        get_network_policy,
        get_quota_reset_info,
    )
    from aistudio_api.domain.errors import is_captcha_challenge_payload
    from aistudio_api.infrastructure.utils import activity_log, error_log

    rotator = runtime_state.rotator
    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    needing_verification = (
        service.list_needing_verification() if service is not None else []
    )
    stats = rotator.get_all_stats() if rotator is not None else {}

    total = len(accounts)
    enabled = sum(1 for a in accounts if a.enabled)
    available = 0
    cooling = 0
    expired = 0
    network_hold = 0
    model_cooling: dict[str, int] = {}
    for acc in accounts:
        st = stats.get(acc.id)
        if st is None or not acc.enabled:
            continue
        if st.get("session_expired"):
            expired += 1
            continue
        if int(str(st.get("cooldown_remaining") or 0)) > 0:
            cooling += 1
        else:
            available += 1
        if int(str(st.get("network_avoid_remaining") or 0)) > 0:
            network_hold += 1
        raw_cooling = st.get("model_cooldowns")
        if isinstance(raw_cooling, dict):
            for model_key in raw_cooling:
                model_cooling[str(model_key)] = model_cooling.get(str(model_key), 0) + 1

    quota = get_quota_reset_info()
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        get_configured_model_aliases,
    )

    return {
        "pool": {
            "total": total,
            "enabled": enabled,
            "disabled": total - enabled,
            "available": available,
            "cooling": cooling,
            "session_expired": expired,
            "network_hold": network_hold,
            "needs_verification": len(needing_verification),
        },
        "quota_reset": quota,
        "network_policy": get_network_policy(),
        "enhancements": get_configured_enhancements(),
        "verification": {
            "count": len(needing_verification),
            "accounts": [
                {
                    "id": acc.id,
                    "name": acc.name,
                    "email": acc.email,
                    "auth_user": acc.auth_user,
                    "tier": acc.tier,
                    "enabled": acc.enabled,
                    "reason": acc.verification_reason,
                    "kind": "captcha"
                    if is_captcha_challenge_payload(str(acc.verification_reason or ""))
                    else "account",
                    "verify_url": "https://aistudio.google.com/",
                }
                for acc in needing_verification
            ],
        },
        "errors": error_log.summary(),
        "cookies": cookie_keepalive.snapshot(accounts),
        "activity": {
            "active": activity_log.active_count(),
        },
        "model_aliases": get_configured_model_aliases(),
        "models_cooling": model_cooling,
        "protocols": {
            "google": {
                "base_url": "/v1beta",
                "example_path": "/v1beta/models/{model}:generateContent",
                "auth_headers": ["x-goog-api-key", "key query"],
            },
            "openai": {
                "base_url": "/v1",
                "example_path": "/v1/chat/completions",
                "auth_headers": ["Authorization: Bearer <api_key>"],
            },
        },
        "server_time": time.time(),
    }


@protected_router.post("/pool/models/live")
async def pool_models_live(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    probe: bool = False,
    refresh: bool = True,
) -> dict[str, object]:
    """实时向 Google 拉取「当前账号此刻能调用」的模型清单。

    - ``refresh=true``：跳过缓存，直接打上游 ``/models``；
    - ``probe=true``：对每个模型再发一次 ``countTokens`` 探活（慢，但能确认真的可调用）。
    返回的每个模型都附带 ``-流式`` / ``-假流式`` / ``-抗截断`` 三个可用名字。
    """
    from aistudio_api.application.enhancements import is_chat_model
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None
    started = time.perf_counter()
    models = await model_discovery.get_models(
        session=session, force_refresh=bool(refresh)
    )
    warnings: list[str] = []
    replies: dict[str, str] = {}
    if probe and client is not None:
        import asyncio

        async def _ping(model_id: str) -> tuple[str, str]:
            try:
                await client.count_tokens(
                    f"models/{model_id}",
                    {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]},
                )
                return model_id, "ok"
            except Exception as exc:
                return model_id, f"{type(exc).__name__}: {exc}"[:200]

        results = await asyncio.gather(*[_ping(str(m.get("id") or "")) for m in models])
        replies = dict(results)
        failed = [k for k, v in replies.items() if v != "ok"]
        if failed:
            warnings.append(f"{len(failed)} 个模型探活失败（可能是该账号不可用/额度不足）")

    rows: list[dict[str, object]] = []
    for item in models:
        model_id = str(item.get("id") or item.get("name") or "").removeprefix("models/")
        if not model_id:
            continue
        rows.append(
            {
                "id": model_id,
                "displayName": item.get("displayName") or model_id,
                "chat": is_chat_model(model_id),
                "input_limit": item.get("inputTokenLimit"),
                "output_limit": item.get("outputTokenLimit"),
                "tier": item.get("tier") or item.get("requiredTier"),
                "probe": replies.get(model_id) if probe else None,
                "variants": [
                    f"{model_id}-流式",
                    f"{model_id}-假流式",
                    f"{model_id}-抗截断",
                ],
            }
        )
    account = (
        runtime_state.account_service.get_active_account()
        if runtime_state.account_service is not None
        else None
    )
    return {
        "ok": True,
        "count": len(rows),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "source": "upstream" if refresh else "cache",
        "probed": bool(probe),
        "account": {
            "id": getattr(account, "id", None),
            "email": getattr(account, "email", None),
            "auth_user": getattr(account, "auth_user", None),
            "tier": getattr(account, "tier", None),
        },
        "warnings": warnings,
        "models": rows,
    }


@protected_router.get("/pool/cookies")
async def pool_cookies(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """Cookie 保活状态：上次续期时间、每个账号 Cookie 年龄与最近结果。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    snap = cookie_keepalive.snapshot(accounts)
    return {"config": get_configured_cookie_keepalive(), **snap}


@protected_router.put("/pool/cookies")
async def pool_cookies_update(
    payload: dict[str, object] = Body(default_factory=dict),
) -> dict[str, object]:
    """自由修改 Cookie 续期参数：enabled / interval_minutes（1-240）/ refresh_on_expired。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.gateway.model_defaults import (
        set_cookie_keepalive,
    )

    allowed = {
        "enabled",
        "interval_minutes",
        "refresh_on_expired",
        "browser_mode",
        "browser_interval_minutes",
        "extension_interval_minutes",
    }
    unknown = set(payload) - allowed
    if unknown:
        raise HTTPException(400, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    interval = payload.get("interval_minutes")
    if interval is not None and (
        not isinstance(interval, (int, float))
        or isinstance(interval, bool)
        or not 1 <= float(interval) <= 240
    ):
        raise HTTPException(400, detail="interval_minutes 必须是 1~240 的数字（分钟）")
    b_interval = payload.get("browser_interval_minutes")
    if b_interval is not None and (
        not isinstance(b_interval, (int, float))
        or isinstance(b_interval, bool)
        or not 3 <= float(b_interval) <= 720
    ):
        raise HTTPException(
            400, detail="browser_interval_minutes 必须是 3~720 的数字（分钟）"
        )
    mode = payload.get("browser_mode")
    if mode is not None and str(mode) not in ("hidden", "headless", "off"):
        raise HTTPException(
            400, detail="browser_mode 只能是 hidden / headless / off"
        )
    cfg = set_cookie_keepalive(payload)
    from aistudio_api.infrastructure.browser import extension_bridge

    cookie_keepalive.notify_config_changed()
    extension_bridge.notify_config_changed()
    logger.info(
        "Cookie 续期参数已更新: enabled=%s, interval=%s 分钟, ext_interval=%s 分钟",
        cfg.get("enabled"),
        cfg.get("interval_minutes"),
        cfg.get("extension_interval_minutes"),
    )
    return {"ok": True, "config": cfg, "status": cookie_keepalive.snapshot()}


@protected_router.post("/pool/cookies/refresh")
async def pool_cookies_refresh(
    account_ids: list[str] | None = Body(default=None),
) -> dict[str, object]:
    """立刻给所有（或指定）账号续期一次 Cookie。"""
    from aistudio_api.application import cookie_keepalive

    return await cookie_keepalive.refresh_all(
        reason="manual",
        only_ids=account_ids or None,
        force=bool(account_ids),
    )


@protected_router.get("/pool/activity")
async def pool_activity(limit: int = 100) -> dict[str, object]:
    """实时调用活动：进行中数量 + 最近记录（时间/模型/方式/结果/token/耗时）。"""
    from aistudio_api.infrastructure.utils import activity_log

    return activity_log.snapshot(limit=limit)


@protected_router.delete("/pool/activity")
async def pool_activity_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils import activity_log

    cleared = activity_log.clear()
    logger.info("已清空调用活动记录: count=%d", cleared)
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/logs")
async def pool_logs(
    limit: int = 200, level: str | None = None
) -> dict[str, object]:
    """实时后端运行日志（含启动、请求、Cookie 同步、告警与错误）。"""
    from aistudio_api.infrastructure.utils.logger import (
        get_log_level,
        get_recent_logs,
    )

    items = get_recent_logs(limit=limit, level=level)
    return {
        "level": get_log_level(),
        "count": len(items),
        "items": items,
    }


@protected_router.delete("/pool/logs")
async def pool_logs_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils.logger import clear_recent_logs

    cleared = clear_recent_logs()
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/model-quotas")
async def pool_model_quotas(
    runtime_state: RuntimeState = Depends(get_runtime_state),
    chat_only: bool = True,
) -> dict[str, object]:
    """汇总号池内所有可用模型今日的剩余次数 / 总额度进度条数据（供首页直接展示）。"""
    from aistudio_api.application.account_rotator import get_quota_reset_info
    from aistudio_api.application.enhancements import is_chat_model
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    service = runtime_state.account_service
    rotator = runtime_state.rotator
    client = getattr(runtime_state, "client", None)
    session = client.session if client is not None else None

    accounts = service.list_accounts() if service is not None else []
    all_stats = rotator.get_all_stats() if rotator is not None else {}

    discovered = await model_discovery.get_models(session=session, force_refresh=False)
    model_entries: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for item in discovered:
        mid = str(item.get("id") or item.get("name") or "").removeprefix("models/")
        if not mid or mid in seen_ids:
            continue
        is_chat = is_chat_model(mid)
        if chat_only and not is_chat:
            continue
        seen_ids.add(mid)
        model_entries.append(
            {
                "id": mid,
                "displayName": str(item.get("displayName") or mid),
                "chat": is_chat,
            }
        )

    # 若上游列表尚未拉取到，兜底展示号池已发生过调用的模型
    if not model_entries:
        for st in all_stats.values():
            today_models = st.get("today_models")
            if not isinstance(today_models, dict):
                continue
            for mid in today_models:
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    model_entries.append(
                        {"id": mid, "displayName": mid, "chat": is_chat_model(mid)}
                    )

    active_accounts = [
        acc
        for acc in accounts
        if acc.enabled and not getattr(acc, "needs_verification", False)
    ]

    cards: list[dict[str, object]] = []
    for m in model_entries:
        mid = str(m["id"])
        req_tiers = sorted(model_discovery.get_required_tiers(mid))
        total_quota = 0
        used_requests = 0
        remaining_requests = 0
        total_tokens = 0
        eligible_count = 0
        available_count = 0
        cooling_count = 0
        account_details: list[dict[str, object]] = []

        for acc in active_accounts:
            st = all_stats.get(acc.id, {})
            if st.get("session_expired"):
                continue
            tier = getattr(acc, "tier", "Free") or "Free"
            if not model_discovery.is_model_allowed_for_tier(mid, tier):
                continue
            eligible_count += 1
            limits = resolve_tier_quota_limits(tier, mid)
            acc_quota = max(1, int(limits.daily_limit))

            today_models = st.get("today_models")
            m_usage = (
                today_models.get(mid)
                if isinstance(today_models, dict) and isinstance(today_models.get(mid), dict)
                else {}
            )
            acc_used = int(m_usage.get("requests") or 0)
            acc_tokens = int(m_usage.get("total_tokens") or 0)
            acc_cd = int(m_usage.get("cooldown_remaining") or 0)
            acc_rem = 0 if acc_cd > 0 else max(0, acc_quota - acc_used)

            total_quota += acc_quota
            used_requests += acc_used
            total_tokens += acc_tokens
            if acc_cd > 0 or acc_rem <= 0:
                cooling_count += 1
            else:
                available_count += 1
                remaining_requests += acc_rem

            account_details.append(
                {
                    "id": acc.id,
                    "email": acc.email or acc.name,
                    "auth_user": acc.auth_user,
                    "tier": tier,
                    "used": acc_used,
                    "quota": acc_quota,
                    "remaining": acc_rem,
                    "cooldown": acc_cd,
                }
            )

        remain_pct = (
            round((remaining_requests / max(1, total_quota)) * 100, 1)
            if total_quota > 0
            else 0.0
        )
        if eligible_count == 0:
            status = "locked" if req_tiers else "unavailable"
        elif available_count == 0 or remaining_requests <= 0:
            status = "cooling"
        elif remain_pct <= 20:
            status = "low"
        else:
            status = "available"

        cards.append(
            {
                "id": mid,
                "displayName": m["displayName"],
                "chat": bool(m["chat"]),
                "status": status,
                "total_quota": total_quota,
                "used_requests": used_requests,
                "remaining_requests": remaining_requests,
                "remain_pct": remain_pct,
                "eligible_accounts": eligible_count,
                "available_accounts": available_count,
                "cooling_accounts": cooling_count,
                "total_tokens": total_tokens,
                "required_tiers": req_tiers,
                "variants": [f"{mid}-流式", f"{mid}-假流式", f"{mid}-抗截断"],
                "accounts": account_details,
            }
        )

    # 可用模型优先排在前面，按剩余次数/名称排序
    status_order = {"available": 0, "low": 1, "cooling": 2, "locked": 3, "unavailable": 4}
    cards.sort(
        key=lambda c: (
            status_order.get(str(c["status"]), 9),
            -int(str(c["remaining_requests"])),
            str(c["id"]),
        )
    )

    return {
        "ok": True,
        "count": len(cards),
        "quota_reset": get_quota_reset_info(),
        "models": cards,
    }


@protected_router.get("/pool/errors")
async def pool_errors(limit: int = 100, status: int | None = None) -> dict[str, object]:
    """最近报错记录：完整保留状态码、上游原始消息、账号、路径、堆栈片段。"""
    from aistudio_api.infrastructure.utils import error_log

    return {
        "items": error_log.list_errors(limit=limit, status=status),
        **error_log.summary(),
    }


@protected_router.get("/pool/errors/{error_id}")
async def pool_error_detail(error_id: str) -> dict[str, object]:
    from aistudio_api.infrastructure.utils import error_log

    item = error_log.get_error(error_id)
    if item is None:
        raise HTTPException(404, detail=f"未找到报错记录: {error_id}")
    return item


@protected_router.delete("/pool/errors")
async def pool_errors_clear() -> dict[str, object]:
    from aistudio_api.infrastructure.utils import error_log

    cleared = error_log.clear_errors()
    logger.info("已清空报错记录: count=%d", cleared)
    return {"ok": True, "cleared": cleared}


@protected_router.get("/pool/quota-reset")
async def get_pool_quota_reset() -> dict[str, object]:
    """读取每日额度刷新时刻配置。"""
    from aistudio_api.application.account_rotator import get_quota_reset_info

    return get_quota_reset_info()


class EnhancementsUpdateRequest(BaseModel):
    anti_truncation: dict[str, object] | None = None
    fake_stream: dict[str, object] | None = None


@protected_router.get("/pool/enhancements")
async def get_pool_enhancements() -> dict[str, object]:
    """读取网关增强能力配置（抗截断 / 假流式）与模型名兼容表。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        get_configured_model_aliases,
    )

    return {
        "enhancements": get_configured_enhancements(),
        "model_aliases": get_configured_model_aliases(),
    }


@protected_router.put("/pool/enhancements")
async def update_pool_enhancements(
    req: EnhancementsUpdateRequest,
) -> dict[str, object]:
    """修改抗截断 / 假流式配置并热重载（写入 config.yaml）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_enhancements,
        validate_config_sections,
    )

    config_path = _resolve_config_path(None)
    raw_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed: object = yaml.safe_load(raw_text) if raw_text.strip() else {}
    if not isinstance(parsed, dict):
        parsed = {}
    current = get_configured_enhancements()
    enh: dict[str, object] = {}
    for section, base in current.items():
        enh[section] = dict(base) if isinstance(base, dict) else base
    if req.anti_truncation:
        at = enh.get("anti_truncation")
        at_dict = dict(at) if isinstance(at, dict) else {}
        at_dict.update(req.anti_truncation)
        enh["anti_truncation"] = at_dict
    if req.fake_stream:
        fs = enh.get("fake_stream")
        fs_dict = dict(fs) if isinstance(fs, dict) else {}
        fs_dict.update(req.fake_stream)
        enh["fake_stream"] = fs_dict
    parsed["enhancements"] = enh
    try:
        validate_config_sections(parsed)
    except ValueError as e:
        raise HTTPException(400, detail=f"配置校验失败: {e}") from e

    config_path.write_text(
        yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    invalidate_config_cache()
    at_cfg = enh.get("anti_truncation")
    fs_cfg = enh.get("fake_stream")
    logger.info(
        "已更新增强配置: anti_truncation=%s, fake_stream=%s",
        at_cfg.get("enabled") if isinstance(at_cfg, dict) else "?",
        fs_cfg.get("enabled") if isinstance(fs_cfg, dict) else "?",
    )
    return {"ok": True, "enhancements": enh}


@protected_router.put("/pool/quota-reset")
async def update_pool_quota_reset(req: QuotaResetUpdateRequest) -> dict[str, object]:
    """修改每日额度刷新时刻（写入 config.yaml 的 rotator.quota_reset 并热重载）。"""
    from zoneinfo import ZoneInfo

    from aistudio_api.application.account_rotator import get_quota_reset_info
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_quota_reset,
        validate_config_sections,
    )

    current = get_configured_quota_reset()
    tz_name = (req.timezone or str(current.get("timezone") or "Asia/Shanghai")).strip()
    hour = int(current.get("hour", 16) if req.hour is None else req.hour)
    minute = int(current.get("minute", 0) if req.minute is None else req.minute)

    try:
        ZoneInfo(tz_name)
    except Exception as e:
        raise HTTPException(400, detail=f"无效的 IANA 时区: {tz_name}") from e
    if not 0 <= hour <= 23:
        raise HTTPException(400, detail="hour 必须在 0~23 之间")
    if not 0 <= minute <= 59:
        raise HTTPException(400, detail="minute 必须在 0~59 之间")

    config_path = _resolve_config_path(None)
    raw_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed: object = yaml.safe_load(raw_text) if raw_text.strip() else {}
    if not isinstance(parsed, dict):
        parsed = {}
    rotator_cfg = parsed.get("rotator")
    if not isinstance(rotator_cfg, dict):
        rotator_cfg = {}
    rotator_cfg["quota_reset"] = {
        "timezone": tz_name,
        "hour": hour,
        "minute": minute,
    }
    parsed["rotator"] = rotator_cfg
    try:
        validate_config_sections(parsed)
    except ValueError as e:
        raise HTTPException(400, detail=f"配置校验失败: {e}") from e

    config_path.write_text(
        yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    invalidate_config_cache()
    logger.info("已更新每日额度刷新时刻: timezone=%s, %02d:%02d", tz_name, hour, minute)
    return {"ok": True, **get_quota_reset_info()}


@protected_router.post("/pool/bulk")
async def pool_bulk_action(
    req: PoolBulkRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池批量操作：启用 / 停用 / 删除 / 清除冷却。"""
    rotator = runtime_state.rotator
    service = runtime_state.account_service
    if rotator is None or service is None:
        raise HTTPException(503, detail="账号服务未初始化")

    action = (req.action or "").strip().lower()
    ids = [a for a in req.account_ids if a]
    if action in ("enable", "disable", "delete") and not ids:
        raise HTTPException(400, detail="该操作需要提供 account_ids")

    affected: list[str] = []
    if action in ("enable", "disable"):
        enabled = action == "enable"
        for acc_id in ids:
            updated = service.toggle_account_enabled(acc_id, enabled)
            if updated is not None:
                affected.append(acc_id)
                if enabled:
                    rotator.clear_cooldown(acc_id)
    elif action == "delete":
        for acc_id in ids:
            if service.delete_account(acc_id):
                rotator.remove_account(acc_id)
                affected.append(acc_id)
    elif action in ("clear_cooldown", "reset"):
        if ids:
            for acc_id in ids:
                rotator.clear_cooldown(acc_id, model=req.model, reset_network=True)
                affected.append(acc_id)
        else:
            rotator.clear_all_cooldowns(reset_network=True)
            affected = [a.id for a in service.list_accounts()]
    else:
        raise HTTPException(
            400, detail="不支持的操作，仅支持 enable/disable/delete/clear_cooldown"
        )

    return {
        "ok": True,
        "action": action,
        "affected": len(affected),
        "account_ids": affected,
        "accounts": rotator.get_all_stats(),
    }


@protected_router.post("/pool/import")
async def pool_import(
    req: PoolImportRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池批量导入：一次粘贴多段 Google Cookie，每段建成一个账号。"""
    import secrets

    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        parse_cookie_string,
    )

    service = runtime_state.account_service
    if service is None:
        raise HTTPException(503, detail="账号服务未初始化")

    blocks = split_cookie_blocks(req.content)
    if not blocks:
        raise HTTPException(400, detail="未解析到任何 Cookie 内容")

    prefix = (req.name_prefix or "Google Account").strip() or "Google Account"
    group = (req.group or "default").strip() or "default"
    created: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    had_active = service.get_active_account() is not None

    for index, block in enumerate(blocks, start=1):
        storage_state = parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            failed.append({"index": index, "reason": "未解析到有效 cookie 字段"})
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name")
        }
        # 去重：同一登录会话（SAPISID/SID 锚点相同）只更新，不重复建号
        if req.dedupe and cookie_dict:
            from aistudio_api.infrastructure.account.cookie_parser import (
                compute_session_anchor,
                load_cookies_from_auth_file,
                probe_google_accounts_infinite,
            )

            anchor = compute_session_anchor(cookie_dict)
            if anchor:
                matched_existing = [
                    existing
                    for existing in service.list_accounts()
                    if (
                        (path := service.get_account_auth_path(existing.id)) is not None
                        and compute_session_anchor(load_cookies_from_auth_file(path))
                        == anchor
                    )
                ]
                if matched_existing:
                    # 优先选一个已启用的账号做锚点回写；update_account_cookies 会把同源兄弟全部同步更新
                    target_acc = next(
                        (a for a in matched_existing if a.enabled), matched_existing[0]
                    )
                    synced_ids = service.update_account_cookies(
                        account_id=target_acc.id,
                        new_cookies=cookie_dict,
                        rotated_at=time.time(),
                    )
                    # 同步解除登录态失效锁定并记录保活成功
                    if runtime_state.rotator is not None:
                        for sid in {target_acc.id, *synced_ids}:
                            runtime_state.rotator.clear_cooldown(sid)
                    created.append(
                        {
                            "id": target_acc.id,
                            "name": target_acc.name,
                            "index": index,
                            "verdict": "updated",
                            "verdict_note": f"同一登录会话，已同步更新 {len(set([target_acc.id, *synced_ids]))} 个账号 Cookie",
                        }
                    )
                    continue

            # 首次由浏览器扩展/单块导入且带 dedupe 时：先尝试自动探活多账号 (u/0..u/N)
            # 这样新导入的号也能自动带上邮箱、订阅等级和全部多登子账号，而不是建出 email=null 的单号
            try:
                probed = await probe_google_accounts_infinite(cookie_dict)
            except Exception:
                probed = []
            if probed:
                import secrets as _secrets

                cid = f"cookie_{_secrets.token_hex(4)}"
                metas = service.batch_import_accounts(
                    probed_list=probed,
                    storage_state=storage_state,
                    prefix=prefix,
                    cookie_id=cid,
                )
                for meta in metas:
                    if group and meta.group != group:
                        service.update_account_group(meta.id, group)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.add_account(meta.id)
                        runtime_state.rotator.clear_cooldown(meta.id)
                    created.append(
                        {
                            "id": meta.id,
                            "name": meta.name,
                            "index": index,
                            "verdict": "alive",
                            "verdict_note": f"自动识别 u/{meta.auth_user} ({meta.email or '未知邮箱'}, {meta.tier})",
                        }
                    )
                continue
        check = check_login_cookies(cookie_dict)
        if not check["ok"]:
            warnings.append(
                {
                    "index": index,
                    "missing": check["missing"],
                    "recommended": check["recommended"],
                    "message": "缺少核心登录 Cookie: " + "、".join(check["missing"]),
                }
            )
        # 导入前先探活：区分「Cookie 有效」和「导进来了但这套已经废了」
        verdict = "unknown"
        verdict_note = None
        if req.verify and cookie_dict:
            from aistudio_api.infrastructure.account.cookie_parser import (
                probe_aistudio_session,
            )

            try:
                alive, note = await probe_aistudio_session(cookie_dict)
                verdict = "alive" if alive else "dead"
                verdict_note = note
            except Exception as exc:
                verdict_note = str(exc)
        try:
            account = service.save_account_from_cookies(
                name=f"{prefix} #{index}",
                email=None,
                storage_state=storage_state,
                auth_user="0",
                cookie_id=f"cookie_{secrets.token_hex(4)}",
                tier="Free",
                group=group,
            )
        except Exception as e:  # 单个账号失败不影响整批导入
            failed.append({"index": index, "reason": str(e)})
            continue
        rotator = runtime_state.rotator
        if rotator is not None:
            rotator.add_account(account.id)
        created.append(
            {
                "id": account.id,
                "name": account.name,
                "index": index,
                "verdict": verdict,
                "verdict_note": verdict_note,
            }
        )
        if verdict == "dead":
            warnings.append(
                {
                    "index": index,
                    "missing": [],
                    "recommended": [],
                    "message": (
                        "这套 Cookie 当前已失效（Google 侧会话判废）。"
                        "请在该浏览器里打开 AI Studio 刷新一下，用 Cookie-Editor 重新导出后再导入。"
                    ),
                }
            )

    client = runtime_state.client
    if created and not had_active and client is not None and client.session is not None:
        first_id = str(created[0]["id"])
        try:
            await service.activate_account(first_id, client.session)
        except Exception as e:
            logger.warning("号池导入后激活首个账号失败: %s", e)

    # 后台补齐新导入账号的邮箱与订阅等级（不阻塞响应）
    new_ids = [
        str(item["id"])
        for item in created
        if item.get("verdict") not in ("updated",) and item.get("id")
    ]
    if new_ids:
        import asyncio as _asyncio

        async def _enrich_imported(ids: list[str]) -> None:
            from aistudio_api.infrastructure.account.cookie_parser import (
                load_cookies_from_auth_file as _load_c,
                probe_account_benefit_tier as _probe_tier,
                probe_account_email as _probe_email,
            )

            for aid in ids:
                acc_obj = service.get_account(aid)
                apath = service.get_account_auth_path(aid)
                if not acc_obj or not apath:
                    continue
                cdict = _load_c(apath)
                if not cdict:
                    continue
                if not acc_obj.email:
                    with contextlib.suppress(Exception):
                        em = await _probe_email(
                            cdict, auth_user=acc_obj.auth_user or "0"
                        )
                        if em:
                            service.update_account_email(aid, em)
                with contextlib.suppress(Exception):
                    tier = await _probe_tier(
                        cdict, auth_user=acc_obj.auth_user or "0", default=None
                    )
                    if tier:
                        service.update_account_tier(aid, tier)

        _asyncio.create_task(_enrich_imported(new_ids))

    logger.info(
        "号池批量导入完成: 成功=%d, 失败=%d, 识别块数=%d, 缺 Cookie 提示=%d",
        len(created),
        len(failed),
        len(blocks),
        len(warnings),
    )
    return {
        "ok": True,
        "imported_count": len(created),
        "failed_count": len(failed),
        "accounts": created,
        "failed": failed,
        "warnings": warnings,
        "warning_count": len(warnings),
        "total_blocks": len(blocks),
        "pairing_note": "账号邮箱与订阅等级会在后台自动探活补齐",
    }


class ExtensionSyncRequest(BaseModel):
    cookies: list[dict[str, object]] | str | None = None
    content: str | None = None
    source_url: str | None = None
    reason: str = "extension"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionReportRequest(BaseModel):
    request_id: str | None = None
    ok: bool = False
    logged_in: bool = False
    message: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionImportAllRequest(BaseModel):
    stores: list[list[dict[str, object]]] | None = None
    cookies: list[dict[str, object]] | str | None = None
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "import_all"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionTriggerRequest(BaseModel):
    account_id: str | None = None
    instance_id: str | None = None
    force_tab: bool = True
    open_browser: bool = False
    mode: str = "update_only"
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "manual_ui"


class BrowserProfileSettingRequest(BaseModel):
    profile_key: str
    auto_launch: bool | None = None
    display_name: str | None = None


class BrowserLaunchRequest(BaseModel):
    profile_key: str | None = None
    url: str | None = None


@protected_router.post("/pool/extension/sync")
async def pool_extension_sync(
    req: ExtensionSyncRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """接收浏览器扩展推送的 Google PG Cookie，严格仅更新号池已有账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    payload: object = req.cookies if req.cookies is not None else (req.content or "")
    return await extension_bridge.sync_pool_cookies_only(
        payload,
        runtime_state=runtime_state,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@protected_router.post("/pool/extension/import-all")
async def pool_extension_import_all(
    req: ExtensionImportAllRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """接收扩展采集的全部 Cookie，自动探活并一键导入/更新全部 Google 账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    payload: object = req.stores if req.stores is not None else (req.cookies or [])
    return await extension_bridge.import_all_from_extension(
        payload,
        runtime_state=runtime_state,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@protected_router.get("/pool/extension/wait")
async def pool_extension_wait(
    timeout: float = 25.0,
    version: str | None = None,
    browser: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, object]:
    """扩展后台长轮询等待刷新指令。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return await extension_bridge.wait_for_command(
        timeout=timeout,
        version=version,
        browser_hint=browser,
        instance_id=instance_id,
        browser_label=browser_label,
    )


@protected_router.post("/pool/extension/report")
async def pool_extension_report(req: ExtensionReportRequest) -> dict[str, object]:
    """扩展回报无法获取登录态或刷新异常。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.report_from_extension(
        request_id=req.request_id,
        ok=req.ok,
        logged_in=req.logged_in,
        message=req.message,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@protected_router.get("/pool/extension/status")
async def pool_extension_status() -> dict[str, object]:
    """查询浏览器扩展连接状态、上次同步结果与启动偏好。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.get_status()


@protected_router.get("/pool/extension/browsers")
async def pool_extension_browsers(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """列出本机所有安装了本扩展的浏览器配置文件、在线实例及名下账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.get_browsers_overview(runtime_state)


@protected_router.put("/pool/extension/browsers/settings")
async def pool_extension_browser_settings(
    req: BrowserProfileSettingRequest,
) -> dict[str, object]:
    """开启/关闭指定已装扩展浏览器的自动启动，或设置显示别名。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    return extension_bridge.update_browser_profile_setting(
        req.profile_key,
        auto_launch=req.auto_launch,
        display_name=req.display_name,
    )


@protected_router.post("/pool/extension/browsers/launch")
async def pool_extension_browser_launch(
    req: BrowserLaunchRequest = Body(default_factory=BrowserLaunchRequest),
) -> dict[str, object]:
    """启动单个指定浏览器配置或全部未禁用的已装扩展浏览器打开 PG。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    target_url = req.url or extension_bridge.PG_URL
    if req.profile_key:
        browser, _, pdir = req.profile_key.partition(":")
        return extension_bridge.open_pg_in_real_browser(
            target_url,
            preferred_browser=browser or None,
            profile_dir=pdir or None,
        )
    return extension_bridge.launch_enabled_extension_browsers(target_url)


@protected_router.post("/pool/extension/trigger")
async def pool_extension_trigger(
    req: ExtensionTriggerRequest = Body(default_factory=ExtensionTriggerRequest),
) -> dict[str, object]:
    """触发真实浏览器扩展无感知刷新或打开真实浏览器 PG 页。"""
    from aistudio_api.infrastructure.browser import extension_bridge

    if req.open_browser:
        opened = extension_bridge.launch_enabled_extension_browsers()
        if not opened.get("launched"):
            opened = extension_bridge.open_pg_in_real_browser()
        if extension_bridge.is_connected():
            res = await extension_bridge.request_refresh(
                account_id=req.account_id,
                force_tab=False,
                reason=req.reason,
                timeout=15.0,
            )
            return {**res, "opened_browser": opened}
        return {
            "ok": True,
            "opened_browser": opened,
            "message": "已在已启用的真实浏览器打开 Google AI Studio PG，请确认已登录并开启同步扩展",
        }
    return await extension_bridge.request_refresh(
        account_id=req.account_id,
        instance_id=req.instance_id,
        force_tab=req.force_tab,
        mode=req.mode,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        timeout=25.0 if req.mode == "import_all" else 20.0,
    )


def _detect_lan_ipv4_addresses() -> list[str]:
    """探测本机非回环、非虚拟链路本地 (169.254.x.x) 的 IPv4 地址，优先列出内网私有网段。"""
    import ipaddress
    import socket

    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str) -> None:
        ip = ip.strip()
        if not ip or ip in seen or ip.startswith("127.") or ip.startswith("169.254."):
            return
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if addr.is_loopback or addr.is_link_local or addr.is_multicast:
            return
        seen.add(ip)
        ips.append(ip)

    # 1. 通过 UDP connect 探测默认出网网卡对应的本机 IP（不发送任何数据包）
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("223.5.5.5", 80))
            _add(str(s.getsockname()[0]))
    except OSError:
        pass

    # 2. 补充主机名解析到的其他网卡 IPv4（如多网卡/Wi-Fi + 有线）
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    # 将常见真实局域网 IP（192.168/10/172.16-31）排在 198.18.x.x（TUN 代理虚拟网卡）和 .56.1 之前
    def _ip_priority(ip: str) -> tuple[int, int]:
        if ip.startswith("198.18.") or ip.startswith("198.19."):
            return (2, 0)
        if ip.endswith(".56.1"):
            return (1, 0)
        return (0, 0)

    ips.sort(key=_ip_priority)
    return ips


@protected_router.get("/pool/network-info")
async def pool_network_info(request: Request) -> dict[str, object]:
    """返回局域网/公网/域名调用所需的本机网络信息与安全配置检查结果。"""
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_defaults import get_configured_api_keys

    lan_ips = _detect_lan_ipv4_addresses()
    port = settings.port
    configured_keys = get_configured_api_keys() | settings.api_keys
    host_header = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()

    return {
        "port": port,
        "listen_host": "0.0.0.0",
        "lan_ips": lan_ips,
        "primary_lan_ip": lan_ips[0] if lan_ips else None,
        "current_origin": f"{scheme}://{host_header}" if host_header else f"http://127.0.0.1:{port}",
        "api_key_configured": bool(configured_keys),
        "api_key_count": len(configured_keys),
        "web_password_configured": bool(settings.auth_enabled),
        "firewall_cmd_ps": (
            f'New-NetFirewallRule -DisplayName "aistudio-api-{port}" '
            f'-Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private'
        ),
    }
