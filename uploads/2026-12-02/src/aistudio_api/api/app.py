"""FastAPI application entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from aistudio_api.application.api_service_gemini import classify_gemini_error_payload
from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_logging_settings,
)
from aistudio_api.infrastructure.utils.error_log import record_error
from aistudio_api.infrastructure.utils.logger import (
    dump_request_exchange,
    get_log_level,
    get_logger,
    is_dump_requests_enabled,
    is_dump_to_file_enabled,
    setup_logging,
)

from .dependencies import require_api_key, require_web_auth
from .routes_accounts import router as accounts_router
from .routes_gemini import router as gemini_router
from .routes_models import public_router as models_public_router
from .routes_openai import (
    public_router as openai_public_router,
    router as openai_router,
)
from .routes_system import (
    protected_router as system_protected_router,
    public_router as system_public_router,
)
from .state import runtime_state

_log_cfg = get_configured_logging_settings()
setup_logging(str(_log_cfg.get("level", "INFO")))
logger = get_logger("server")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from aistudio_api.infrastructure.waa.daemon import (
        ensure_signer_ready,
        stop_signer_daemon,
    )

    # 启动时预热本地 WAA IPC 签名子进程
    await ensure_signer_ready()
    from aistudio_api.application.account_rotator import init_rotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    client = AIStudioClient()
    runtime_state.client = client

    # 初始化账号管理服务
    account_store = AccountStore()
    account_service = AccountService(account_store)
    runtime_state.account_service = account_service

    # 初始化黏性账号调度器
    rotator = init_rotator(account_store)
    runtime_state.rotator = rotator

    active_auth_path = account_store.get_active_auth_path()
    if active_auth_path is not None:
        await client.switch_auth(str(active_auth_path))
    logger.info(
        "服务启动完成: port=%d, 账号数=%d",
        settings.port,
        len(account_store.list_accounts()),
    )
    logger.debug(
        "账号列表: %s",
        [
            f"{a.id}(u/{a.auth_user},tier={a.tier},enabled={a.enabled})"
            for a in account_store.list_accounts()
        ],
    )

    async def _auto_refresh_tiers() -> None:
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            load_cookies_from_auth_file,
            probe_account_benefit_tier,
            probe_account_email,
        )

        now_ts = time.time()
        accounts_to_check = [
            a
            for a in account_store.list_accounts()
            if not a.email
            or (a.tier_checked_at is None)
            or (now_ts - (a.tier_checked_at or 0) > 86400 * 3)
        ]
        if not accounts_to_check:
            return

        logger.info("校验账号邮箱与订阅等级: 待检测=%d", len(accounts_to_check))
        upgraded_count = 0
        checked_count = 0
        sem = asyncio.Semaphore(4)

        async with httpx.AsyncClient(
            timeout=8.0, proxy=settings.proxy_url, follow_redirects=True
        ) as probe_client:

            async def _check_one(a):
                nonlocal checked_count, upgraded_count
                apath = account_store.get_auth_path(a.id)
                if not apath:
                    return
                async with sem:
                    try:
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            return
                        if not a.email:
                            em = await probe_account_email(
                                cdict,
                                auth_user=a.auth_user or "0",
                                client=probe_client,
                            )
                            if em:
                                account_store.update_account_email(a.id, em)
                        old_tier = a.tier or "Free"
                        probed_tier = await probe_account_benefit_tier(
                            cdict,
                            auth_user=a.auth_user or "0",
                            client=probe_client,
                            default=None,
                        )
                        if probed_tier is None:
                            logger.debug(
                                "账号 %s (u/%s) 订阅等级探测未成功，保留原等级 %s",
                                a.id,
                                a.auth_user,
                                old_tier,
                            )
                            return
                        checked_count += 1
                        resolved_tier = (
                            "Ultra_20X"
                            if old_tier == "Ultra_20X" and probed_tier == "Ultra"
                            else probed_tier
                        )
                        account_store.update_account_tier(
                            a.id, resolved_tier, checked_at=now_ts
                        )
                        if resolved_tier != old_tier:
                            if old_tier == "Free" and resolved_tier != "Free":
                                upgraded_count += 1
                            logger.info(
                                "账号订阅等级更新: id=%s (u/%s) %s -> %s",
                                a.id,
                                a.auth_user,
                                old_tier,
                                resolved_tier,
                            )
                    except Exception as e:
                        logger.debug("账号 %s 订阅检测失败: %s", a.id, e)

            await asyncio.gather(*(_check_one(a) for a in accounts_to_check))

        logger.info(
            "账号校验完成: 已检测=%d, 付费升级=%d",
            checked_count,
            upgraded_count,
        )

    async def _cookie_rotation_loop() -> None:
        """后台定时轮换账号滚动 Cookie (__Secure-1PSIDTS / SIDCC)，间隔 7 分钟。"""
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            compute_session_anchor,
            load_cookies_from_auth_file,
            probe_aistudio_session,
        )

        await asyncio.sleep(5.0)
        while True:
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_cookie_keepalive,
            )

            keepalive_cfg = get_configured_cookie_keepalive()
            if not keepalive_cfg.get("enabled", True):
                await asyncio.sleep(30.0)
                continue
            interval_min = max(1.0, float(keepalive_cfg.get("interval_minutes", 5) or 5))
            rotate_after = max(30.0, interval_min * 60.0 * 0.8)
            sleep_for = max(15.0, min(60.0, interval_min * 60.0 / 3.0))
            try:
                now_ts = time.time()
                seen_anchors: set[tuple[str, str]] = set()
                accounts = account_store.list_accounts()
                async with httpx.AsyncClient(
                    timeout=15.0, proxy=settings.proxy_url, follow_redirects=False
                ) as rot_client:
                    for acc in accounts:
                        if not acc.enabled:
                            continue
                        st = rotator.get_account_stats(acc.id)
                        if st and st.session_expired:
                            continue
                        last_rot = acc.last_rotated_at or 0.0
                        if last_rot and (now_ts - last_rot < rotate_after):
                            continue
                        apath = account_store.get_auth_path(acc.id)
                        if not apath:
                            continue
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            continue
                        # 同源 Cookie 不同导入代际分别轮换，且在异步操作前保存代际。
                        cookie_id = acc.cookie_id or ""
                        anchor = compute_session_anchor(cdict)
                        if anchor:
                            session_key = (anchor, cookie_id)
                            if session_key in seen_anchors:
                                continue
                            seen_anchors.add(session_key)
                        before_ts = cdict.get("__Secure-1PSIDTS", "")
                        rot_res = await account_service.rotate_account_cookies(
                            acc.id, client.session, client=rot_client
                        )
                        from aistudio_api.application import cookie_keepalive

                        cookie_keepalive.record_account(
                            acc.id,
                            ok=bool(rot_res.get("ok")),
                            changed=bool(rot_res.get("updated")),
                            status=int(rot_res.get("status") or 0),
                            error=None
                            if rot_res.get("ok")
                            else str(rot_res.get("error") or "轮换失败"),
                        )
                        if rot_res.get(
                            "stale"
                        ) is True or not account_service.is_cookie_generation_current(
                            acc.id, cookie_id
                        ):
                            continue
                        status_code = rot_res.get("status", 0)
                        if status_code == 401:
                            alive, _ = await probe_aistudio_session(
                                cdict, client=rot_client
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
                            continue
                        new_cdict = rot_res.get("cookies")
                        after_ts = (
                            new_cdict.get("__Secure-1PSIDTS", "")
                            if isinstance(new_cdict, dict)
                            else ""
                        )
                        if (
                            status_code == 200
                            and before_ts
                            and after_ts
                            and before_ts == after_ts
                        ):
                            alive, _ = await probe_aistudio_session(
                                new_cdict if isinstance(new_cdict, dict) else cdict,
                                client=rot_client,
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("后台 Cookie 轮换巡检异常: %s", e)
            await asyncio.sleep(sleep_for)

    tier_task = asyncio.create_task(_auto_refresh_tiers())
    # Cookie 轮换由 _cookie_rotation_loop 负责（含代际校验与探活），
    # 手动续期/状态展示走 application.cookie_keepalive。
    rotate_task = asyncio.create_task(_cookie_rotation_loop())
    # 后台保活循环：启动后立即对已有账号续期/自检，之后按配置间隔定期续期
    from aistudio_api.application.cookie_keepalive import (
        keepalive_loop,
        silent_browser_keepalive_loop,
    )

    keepalive_task = asyncio.create_task(keepalive_loop())
    silent_task = asyncio.create_task(silent_browser_keepalive_loop())

    yield
    logger.info("正在关闭服务")
    for bg_task in (tier_task, rotate_task, keepalive_task, silent_task):
        if bg_task and not bg_task.done():
            bg_task.cancel()
    if client:
        try:
            await client.close()
        except Exception as e:
            logger.debug("关闭客户端异常: %s", e)
    await stop_signer_daemon()
    runtime_state.client = None
    runtime_state.account_service = None
    runtime_state.rotator = None


app = FastAPI(title="AI Studio API", lifespan=lifespan)


_QUIET_PATHS = (
    "/pool/overview",
    "/pool/activity",
    "/pool/cookies",
    "/pool/errors",
    "/pool/logs",
    "/pool/model-quotas",
    "/pool/enhancements",
    "/pool/extension/wait",
    "/pool/extension/status",
    "/pool/extension/browsers",
    "/rotation",
    "/api/accounts",
    "/health",
)


def _log_request_line(request: Request, path: str, response, elapsed_ms: float) -> None:
    """轮询类接口的 2xx 只记 debug，避免日志被前端刷新刷屏；出错照常 info/warning。"""
    status = response.status_code
    if status < 400 and path.startswith(_QUIET_PATHS):
        logger.debug(
            "HTTP %s %s -> %d (%.1fms)", request.method, path, status, elapsed_ms
        )
        return
    logger.info("HTTP %s %s -> %d (%.1fms)", request.method, path, status, elapsed_ms)


@app.middleware("http")
async def _extension_cors(request: Request, call_next):
    """控制浏览器跨域策略：
    1. /pool/* 仅放行本机浏览器扩展（chrome-extension:// / moz-extension://），防止普通网页窃取管理权限；
    2. /v1/*、/v1beta/* 与 /health 放行标准跨域请求，便于局域网、公网或域名部署的 Web 客户端直接调用。
    """
    origin = request.headers.get("origin") or ""
    path = request.url.path
    is_ext = origin.startswith(("chrome-extension://", "moz-extension://"))
    is_public_api = path == "/health" or path.startswith(("/v1/", "/v1beta/"))

    if request.method == "OPTIONS" and origin and (is_ext or is_public_api):
        allow_origin = origin if is_ext else "*"
        return JSONResponse(
            status_code=204,
            content=None,
            headers={
                "Access-Control-Allow-Origin": allow_origin,
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, x-goog-api-key, x-api-key",
                "Access-Control-Max-Age": "600",
            },
        )
    response = await call_next(request)
    if is_ext and path.startswith("/pool/"):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    elif is_public_api and origin:
        response.headers.setdefault("Access-Control-Allow-Origin", "*")
        response.headers.setdefault(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, x-goog-api-key, x-api-key",
        )
    return response
app.include_router(system_public_router)
app.include_router(system_protected_router, dependencies=[Depends(require_web_auth)])
app.include_router(
    accounts_router, prefix="/api", dependencies=[Depends(require_web_auth)]
)
app.include_router(accounts_router, dependencies=[Depends(require_web_auth)])
app.include_router(gemini_router, dependencies=[Depends(require_api_key)])
# 模型列表默认公开：客户端常在没有/未填 Key 时先探测模型；对话接口仍需鉴权
app.include_router(models_public_router)
app.include_router(openai_public_router)
# OpenAI 兼容协议（/v1/chat/completions 等），与 Google /v1beta 共用同一账号池
app.include_router(openai_router, dependencies=[Depends(require_api_key)])


def _is_openai_path(path: str) -> bool:
    """OpenAI 兼容协议路径（/v1/...），需要返回 OpenAI 风格错误体。"""
    return path.startswith("/v1/") and not path.startswith("/v1beta")


def _request_model_from_path(path: str) -> str | None:
    if path.startswith("/v1beta/models/"):
        return path.removeprefix("/v1beta/models/").split(":", 1)[0] or None
    return None


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    code, msg, status_str = classify_gemini_error_payload(exc)
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    attempt_acc = current_attempt_account() or {}
    # 只有真正进入过模型调用的请求才有账号上下文；鉴权失败/配置错误不该硬安到某个号头上
    generation_path = _request.url.path.startswith(("/v1/", "/v1beta/"))
    active_account = None
    if generation_path and attempt_acc.get("model"):
        active_account = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        ) if not attempt_acc.get("account_id") else None
    resolved_id = attempt_acc.get("account_id") or (
        active_account.id if active_account else None
    )
    resolved_email = attempt_acc.get("account_email") or (
        active_account.email if active_account else None
    )
    resolved_auth_user = attempt_acc.get("auth_user") or (
        active_account.auth_user if active_account else None
    )
    # 上下文里只有账号 id（按 auth 文件路径定位）时，补查一次邮箱
    if (
        resolved_id
        and not resolved_email
        and runtime_state.account_service is not None
    ):
        looked_up = runtime_state.account_service.get_account(resolved_id)
        if looked_up is not None:
            resolved_email = looked_up.email
            resolved_auth_user = resolved_auth_user or looked_up.auth_user
    record = record_error(
        path=_request.url.path,
        method=_request.method,
        status=code,
        message=msg,
        code=status_str,
        model=_request_model_from_path(_request.url.path)
        or (attempt_acc.get("model") if generation_path else None),
        account_id=resolved_id,
        auth_user=resolved_auth_user,
        account_email=resolved_email,
        detail=exc.detail,
        exc=exc,
        source="http",
    )
    if code >= 500:
        logger.error(
            "HTTP %d 异常: path=%s, message=%s, error_id=%s",
            code,
            _request.url.path,
            msg,
            record["id"],
        )
    elif code in (401, 403, 429):
        logger.warning(
            "HTTP %d: path=%s, message=%s, error_id=%s",
            code,
            _request.url.path,
            msg,
            record["id"],
        )
    else:
        logger.info(
            "HTTP %d: path=%s, message=%s, error_id=%s",
            code,
            _request.url.path,
            msg,
            record["id"],
        )
    if _is_openai_path(_request.url.path):
        from aistudio_api.application.openai_compat import OPENAI_STATUS_TO_ERROR_TYPE

        return JSONResponse(
            status_code=code,
            content={
                "error": {
                    "message": msg,
                    "type": OPENAI_STATUS_TO_ERROR_TYPE.get(code, "api_error"),
                    "param": None,
                    "code": code,
                    "error_id": record["id"],
                }
            },
            headers=getattr(exc, "headers", None),
        )
    return JSONResponse(
        status_code=code,
        content={
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
                "error_id": record["id"],
            }
        },
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    code, msg, status_str = 400, str(exc), "INVALID_ARGUMENT"
    record = record_error(
        path=_request.url.path,
        method=_request.method,
        status=code,
        message=msg,
        code=status_str,
        detail=exc.errors(),
        exc=exc,
        source="validation",
    )
    logger.warning(
        "请求参数校验失败: path=%s, error=%s, error_id=%s",
        _request.url.path,
        exc,
        record["id"],
    )
    if _is_openai_path(_request.url.path):
        return JSONResponse(
            status_code=code,
            content={
                "error": {
                    "message": msg,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": code,
                    "error_id": record["id"],
                }
            },
        )
    return JSONResponse(
        status_code=code,
        content={
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
                "error_id": record["id"],
            }
        },
    )


@app.middleware("http")
async def logging_and_dump_middleware(request, call_next):
    """统一请求生命周期日志与请求转储 (DEBUG) 中间件。"""

    start_time = time.perf_counter()
    path = request.url.path

    is_static = path.startswith(("/static", "/assets")) or path in ("/favicon.ico",)
    console_dump = is_dump_requests_enabled() and not is_static
    file_dump = is_dump_to_file_enabled() and not is_static
    dump_enabled = console_dump or file_dump

    req_id = ""
    body_text = None
    client_str = ""
    headers_dict = None
    query_dict = None
    req_model: str | None = None
    if path.startswith("/v1beta/models/"):
        req_model = path.removeprefix("/v1beta/models/").split(":", 1)[0] or None
    elif path == "/v1beta/decisions":
        req_model = "gemini-decision-1"

    if dump_enabled:
        req_id = f"req_{secrets.token_hex(4)}"
        client_str = (
            f"{request.client.host}:{request.client.port}"
            if request.client
            else "unknown"
        )
        headers_dict = dict(request.headers)
        query_dict = dict(request.query_params)
        try:
            body_bytes = await request.body()
            body_text = body_bytes.decode("utf-8", errors="replace")
        except Exception:
            body_text = "(failed to read request body)"

    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        if dump_enabled:
            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=500,
                elapsed_ms=elapsed_ms,
                response_text=f"Internal Server Error (Exception: {exc})",
                model=req_model,
                account_id=active_acc.id if active_acc else None,
                auth_user=active_acc.auth_user if active_acc else None,
                error_detail=str(exc),
                emit_console=console_dump,
            )
        else:
            logger.error(
                "HTTP %s %s -> 500 (%.1fms, %s)",
                request.method,
                path,
                elapsed_ms,
                exc,
            )
        raise exc

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    content_type = response.headers.get("content-type", "")
    is_event_stream = "text/event-stream" in content_type
    is_streaming_resp = (
        is_event_stream or response.headers.get("x-accel-buffering", "").lower() == "no"
    )

    if dump_enabled:
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        req_acc_id = active_acc.id if active_acc else None
        req_auth_user = active_acc.auth_user if active_acc else None

        if is_streaming_resp:
            orig_iterator = response.body_iterator
            captured_chunks: list[bytes] = []
            captured_size = 0
            max_capture_bytes = 512 * 1024

            async def _tee_stream():
                nonlocal captured_size
                stream_err: str | None = None
                try:
                    async for chunk in orig_iterator:
                        raw_chunk = (
                            chunk
                            if isinstance(chunk, bytes)
                            else str(chunk).encode("utf-8")
                        )
                        if captured_size < max_capture_bytes:
                            remaining = max_capture_bytes - captured_size
                            captured_chunks.append(raw_chunk[:remaining])
                            captured_size += len(raw_chunk[:remaining])
                        yield chunk
                except Exception as stream_exc:
                    stream_err = str(stream_exc)
                    raise
                finally:
                    total_ms = (time.perf_counter() - start_time) * 1000
                    resp_text = b"".join(captured_chunks).decode(
                        "utf-8", errors="replace"
                    )
                    dump_request_exchange(
                        req_id=req_id,
                        method=request.method,
                        url=str(request.url),
                        client=client_str,
                        headers=headers_dict or {},
                        query_params=query_dict or {},
                        body_text=body_text,
                        status_code=response.status_code,
                        elapsed_ms=total_ms,
                        response_headers=dict(response.headers),
                        response_text=resp_text or "(empty stream)",
                        is_stream=is_event_stream,
                        model=req_model,
                        account_id=req_acc_id,
                        auth_user=req_auth_user,
                        error_detail=stream_err,
                        emit_console=console_dump,
                    )

            response.body_iterator = _tee_stream()
            if not console_dump:
                _log_request_line(request, path, response, elapsed_ms)
        else:
            try:
                # 读取非流式响应体并重构 iterator 以便正常返回给客户端
                chunks = [chunk async for chunk in response.body_iterator]
                resp_bytes = b"".join(chunks)
                resp_text = resp_bytes.decode("utf-8", errors="replace")

                async def _replay_iterator():
                    for c in chunks:
                        yield c

                response.body_iterator = _replay_iterator()
            except Exception:
                resp_text = "(failed to read response body)"

            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                response_headers=dict(response.headers),
                response_text=resp_text,
                is_stream=False,
                model=req_model,
                account_id=req_acc_id,
                auth_user=req_auth_user,
                emit_console=console_dump,
            )
            if not console_dump:
                _log_request_line(request, path, response, elapsed_ms)
    elif not is_static:
        _log_request_line(request, path, response, elapsed_ms)

    return response


# 挂载前端静态资源与 SPA 路由支持
static_dir = Path(__file__).resolve().parents[1] / "static"
index_html_path = static_dir / "index.html"

if static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.get("/auth/check")
async def auth_check():
    """检查认证状态，用于前端判断是否需要登录。"""
    from aistudio_api.config import settings

    return {"auth_enabled": settings.auth_enabled}


@app.middleware("http")
async def spa_navigation_middleware(request: Request, call_next):
    """统一处理前端 SPA 单页应用导航：浏览器页面直达/刷新响应 index.html，API 请求直通 JSON。"""
    accept = request.headers.get("accept", "")
    is_html_nav = (
        request.method == "GET"
        and "text/html" in accept
        and "application/json" not in accept
    )
    is_api = request.url.path.startswith(
        (
            "/api",
            "/v1beta",
            "/v1/",
            "/models",
            "/auth",
            "/assets",
            "/static",
            "/health",
            "/stats",
            "/rotation",
            "/config",
            "/api-keys",
        )
    )
    is_accounts_spa = request.url.path in (
        "/accounts",
        "/accounts/",
        "/pool",
        "/pool/",
    )
    if is_html_nav and (is_accounts_spa or not is_api) and index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response

    response = await call_next(request)

    if request.url.path.startswith(("/accounts", "/api/accounts")) or is_html_nav:
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "Accept" not in [v.strip() for v in existing_vary.split(",")]:
                response.headers["Vary"] = f"{existing_vary}, Accept"
        else:
            response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )

    return response


@app.get("/")
async def root_index():
    """根路径兜底响应。"""
    if index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    return JSONResponse({"message": "AI Studio API Web UI"})


@app.middleware("http")
async def duplicate_slash_normalize_middleware(request: Request, call_next):
    """把路径里的连续斜杠折叠成单个。

    第三方客户端常把 Base URL 填成 ``http://host/v1/``，再拼接 ``/chat/completions``
    就得到 ``/v1//chat/completions``，Starlette 不会自动归一化，结果是 404。
    这里在路由匹配前统一修正，避免「模型列表能拉、对话 404」这类问题。
    """
    raw_path = request.scope.get("path", "")
    if "//" in raw_path:
        normalized = re.sub(r"/{2,}", "/", raw_path)
        if len(normalized) > 1 and normalized.endswith("/"):
            normalized = normalized.rstrip("/") or "/"
        logger.info("路径双斜杠归一化: %s -> %s", raw_path, normalized)
        request.scope["path"] = normalized
        with contextlib.suppress(Exception):
            request.scope["raw_path"] = normalized.encode("utf-8")
    return await call_next(request)


def main():
    from aistudio_api.config import settings

    parser = argparse.ArgumentParser(description="AI Studio API Server")
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()

    import uvicorn

    logger.info("启动服务: 监听端口=%d, 日志级别=%s", args.port, get_log_level())
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=args.port,
        log_level=get_log_level().lower(),
        log_config=None,
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
