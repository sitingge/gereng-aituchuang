"""Cookie 保活：定期轮换滚动凭据 + 探活，尽量让账号长期不用重导。

Google 的 AI Studio 会话靠一组 Cookie 撑着，其中短效的是
``__Secure-1PSIDTS`` / ``SIDCC`` 这类滚动凭据；只要定期带着它们去访问
Google（``accounts.google.com/RotateCookies``、``aistudio.google.com``），
Google 下发的 ``Set-Cookie`` 就会把有效期往后推。

本模块做三件事：
1. ``refresh_account()``：单个账号「轮换 → 探活 → 回写 → 解除失效隔离」一条龙；
2. ``refresh_all()``：批量续期，并把每次结果记进内存状态，供控制台展示；
3. ``keepalive_loop()``：后台定时调用 ``refresh_all()``，间隔可配置。

注意：如果账号连 ``SID``/``SAPISID`` 都被 Google 判废（例如异地风控、账号被风控），
再续期也救不回来——那种情况只能重新登录导 Cookie。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cookie.keepalive")

_MAX_ERRORS = 20
_LAST_BROWSER: dict[str, float] = {}
_BROWSER_COOLDOWN = 60.0  # 扩展刷新很轻量，同账号 1 分钟内最多触发一次
_state: dict[str, Any] = {
    "running": False,
    "running_since": None,
    "last_run": None,
    "last_run_text": None,
    "last_duration_ms": None,
    "ok": 0,
    "failed": 0,
    "changed": 0,
    "errors": [],
    "accounts": {},
}
_lock = threading.Lock()
_keepalive_wake: asyncio.Event | None = None


def _get_keepalive_wake() -> asyncio.Event:
    global _keepalive_wake
    if _keepalive_wake is None:
        _keepalive_wake = asyncio.Event()
    return _keepalive_wake


def notify_config_changed() -> None:
    """前端修改保活间隔或开关后，立即唤醒后台保活循环按新配置重新计时。"""
    if _keepalive_wake is not None:
        _keepalive_wake.set()


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def record_account(
    account_id: str,
    *,
    ok: bool,
    changed: bool = False,
    status: int | None = None,
    error: str | None = None,
    note: str | None = None,
) -> None:
    """记录单个账号一次续期结果（控制台展示用）。"""
    with _lock:
        entry = _state["accounts"].setdefault(account_id, {})
        entry.update(
            {
                "ok": ok,
                "changed": changed,
                "status": status,
                "error": error,
                "note": note,
                "checked_at": time.time(),
                "checked_at_text": _now_text(),
            }
        )
        if ok:
            entry["last_ok_at"] = time.time()
            entry["last_ok_text"] = _now_text()
            entry["error"] = None
        else:
            entry["error_at"] = time.time()
            entry["error_at_text"] = _now_text()
            _state["errors"].append(
                {"account_id": account_id, "time": _now_text(), "error": error or "未知错误"}
            )
            del _state["errors"][:-_MAX_ERRORS]


def snapshot(accounts: list[Any] | None = None) -> dict[str, Any]:
    """返回保活状态 + 每个账号的 Cookie 年龄。"""
    now = time.time()
    with _lock:
        state = {
            "running": _state["running"],
            "last_run": _state["last_run"],
            "last_run_text": _state["last_run_text"],
            "last_duration_ms": _state["last_duration_ms"],
            "ok": _state["ok"],
            "failed": _state["failed"],
            "changed": _state["changed"],
            "errors": list(_state["errors"]),
            "accounts": {k: dict(v) for k, v in _state["accounts"].items()},
        }
    rows = []
    for acc in accounts or []:
        info = state["accounts"].get(acc.id, {})
        last_rot = getattr(acc, "last_rotated_at", None)
        rows.append(
            {
                "id": acc.id,
                "email": getattr(acc, "email", None),
                "auth_user": getattr(acc, "auth_user", "0"),
                "enabled": getattr(acc, "enabled", True),
                "needs_verification": bool(
                    getattr(acc, "needs_verification", False)
                ),
                "rotated_at": last_rot,
                "age_minutes": round((now - last_rot) / 60, 1) if last_rot else None,
                **info,
            }
        )
    state["rows"] = rows
    return state


async def refresh_account(
    account_id: str,
    *,
    reason: str = "keepalive",
    force: bool = False,
) -> dict[str, Any]:
    """把一个账号的 Cookie 续期一次：轮换 → 探活 → 回写 → 解除失效隔离。"""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
        probe_aistudio_session,
    )

    account_service = runtime_state.account_service
    if account_service is None:
        return {"ok": False, "error": "服务未初始化"}

    account = account_service.get_account(account_id)
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    if account.needs_verification and not force:
        record_account(account_id, ok=False, error="账号需要身份验证，先完成验证")
        return {"ok": False, "error": "账号需要身份验证"}

    auth_path = account_service.get_account_auth_path(account_id)
    if auth_path is None:
        record_account(account_id, ok=False, error="缺少 auth.json")
        return {"ok": False, "error": "缺少 auth.json"}
    before = load_cookies_from_auth_file(auth_path)
    if not before:
        record_account(account_id, ok=False, error="Cookie 为空")
        return {"ok": False, "error": "Cookie 为空"}

    session = runtime_state.client.session if runtime_state.client else None
    result = await account_service.rotate_account_cookies(account_id, session)
    status = int(result.get("status") or 0)
    changed = bool(result.get("updated"))
    ok = bool(result.get("ok"))

    # RotateCookies 与 aistudio 首页访问是 Google 刷新滚动凭据的常规动作；
    # 如果两者都没吐出新 SIDCC，只要后续探活显示页面仍是登录态，也应视为保活成功。
    # 反之如果 RotateCookies 返回 401 或首页跳回登录页，再尝试用真实浏览器续期。
    from aistudio_api.infrastructure.account.cookie_parser import (
        warmup_aistudio_session,
    )

    refreshed = load_cookies_from_auth_file(auth_path) if auth_path else {}
    warm = await warmup_aistudio_session(refreshed or before)
    warm_updated = list(warm.get("updated") or [])
    if warm_updated:
        account_service.update_account_cookies(
            account_id=account_id,
            new_cookies={k: (refreshed or before).get(k, "") for k in warm_updated},
            rotated_at=time.time(),
        )
        changed = True
    if warm.get("alive") is False:
        ok = False
        status = int(warm.get("status") or 0) or status

    note = None
    if not ok:
        # 轮换失败时用一次轻量探活确认会话是不是真的死了
        alive, probe_note = await probe_aistudio_session(before)
        note = probe_note
        if alive:
            # 某些无 LSID 的导入格式 RotateCookies 会跳过，但 aistudio 会话本身依然存活
            ok = True
            status = int(warm.get("status") or 200)
            note = f"轮换跳过/返回 {result.get('skipped') or status}，但页面会话探活正常"
        else:
            ok = False
            note = f"会话已失效：{probe_note or '探活失败'}"
            # 统一走真实浏览器扩展无感知刷新（不再启 Playwright 触发 Google 安全拦截）
            from aistudio_api.infrastructure.browser import extension_bridge

            if extension_bridge.is_connected() and allow_browser_attempt(account_id):
                br = await extension_bridge.request_refresh(
                    account_id=account_id,
                    force_tab=force,
                    reason=f"keepalive_{reason}",
                    timeout=18.0,
                )
                if br.get("ok") and not br.get("needs_login"):
                    ok = True
                    changed = bool(br.get("changed") or br.get("updated_count"))
                    status = 200
                    note = (
                        f"真实浏览器扩展刷新成功，更新 {br.get('updated_count', 0)} 个号池账号"
                    )
                elif br.get("needs_login"):
                    note = "真实浏览器里也是未登录，请在您自己的浏览器打开 Google PG 登录一次"
                else:
                    note = f"浏览器扩展刷新未成功：{br.get('error') or '未知原因'}"
            elif not extension_bridge.is_connected():
                note = "会话已失效且未检测到扩展在线，请在您的浏览器打开 Google PG 同步或手动导入 Cookie"

    if ok and runtime_state.rotator is not None:
        # 续期成功说明凭据可用，解除「登录态失效」隔离，让账号重新参与调度
        runtime_state.rotator.clear_cooldown(account_id)
    if ok:
        # 刷新账号的 last_rotated_at，避免 Age 显示一直变老
        account_service.update_account_cookies(
            account_id=account_id,
            new_cookies=load_cookies_from_auth_file(auth_path) or before,
            rotated_at=time.time(),
        )
    # 如果账号停在被标记失效状态，续期成功时同时记入日志与解除冷却
    record_account(
        account_id,
        ok=ok,
        changed=changed,
        status=status,
        error=None if ok else (result.get("error") or note or "轮换失败"),
        note=note,
    )
    logger.info(
        "Cookie 续期%s: account=%s, reason=%s, status=%s, changed=%s, %s",
        "成功" if ok else "失败",
        account_id,
        reason,
        status,
        changed,
        note or "",
    )
    return {
        "ok": ok,
        "status": status,
        "changed": changed,
        "updated": result.get("updated") or [],
        "note": note,
        "error": None if ok else (result.get("error") or note),
    }


async def refresh_all(
    *,
    reason: str = "keepalive",
    only_ids: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """批量续期（默认所有启用中的账号）。"""
    from aistudio_api.api.state import runtime_state

    service = runtime_state.account_service
    started = time.perf_counter()
    with _lock:
        # 上一轮如果卡住超过 10 分钟（网络挂起等），直接接管，避免永久「进行中」
        if _state["running"]:
            started_at = _state.get("running_since")
            if started_at is None or time.time() - started_at < 600:
                return {"ok": False, "error": "上一轮续期还在进行中，请稍等"}
            logger.warning("上一轮 Cookie 续期疑似卡住，强制接管")
        _state["running"] = True
        _state["running_since"] = time.time()
        _state["ok"] = 0
        _state["failed"] = 0
        _state["changed"] = 0
    results: dict[str, Any] = {}
    try:
        from aistudio_api.infrastructure.browser import extension_bridge

        accounts = service.list_accounts() if service is not None else []
        targets = [
            acc
            for acc in accounts
            if (acc.id in only_ids if only_ids else acc.enabled)
            and (force or not getattr(acc, "needs_verification", False))
        ]
        # 优先走真实浏览器扩展无感知刷新（只更新号池已有账号）
        ext_covered_ids: set[str] = set()
        if targets and extension_bridge.is_connected():
            ext_res = await extension_bridge.request_refresh(
                force_tab=(reason == "manual" or force),
                reason=f"batch_{reason}",
                timeout=18.0,
            )
            if ext_res.get("ok"):
                for m in ext_res.get("matched_accounts") or []:
                    if isinstance(m, dict) and m.get("id"):
                        mid = str(m["id"])
                        ext_covered_ids.add(mid)
                        if any(t.id == mid for t in targets):
                            results[mid] = {
                                "ok": True,
                                "status": 200,
                                "changed": bool(ext_res.get("changed")),
                                "updated": [],
                                "note": "真实浏览器扩展同步",
                                "error": None,
                            }

        for acc in targets:
            if acc.id in ext_covered_ids:
                continue
            try:
                results[acc.id] = await refresh_account(
                    acc.id, reason=reason, force=bool(only_ids)
                )
            except Exception as exc:
                results[acc.id] = {"ok": False, "error": str(exc)}
                record_account(acc.id, ok=False, error=str(exc))
            await asyncio.sleep(0.3)
        with _lock:
            _state["ok"] = sum(1 for r in results.values() if r.get("ok"))
            _state["failed"] = sum(1 for r in results.values() if not r.get("ok"))
            _state["changed"] = sum(1 for r in results.values() if r.get("changed"))
            _state["last_run"] = time.time()
            _state["last_run_text"] = _now_text()
            _state["last_duration_ms"] = round(
                (time.perf_counter() - started) * 1000, 1
            )
        logger.info(
            "Cookie 批量续期完成(%s): 成功=%d, 失败=%d, 有变化的=%d, 耗时=%.0fms",
            reason,
            _state["ok"],
            _state["failed"],
            _state["changed"],
            _state["last_duration_ms"],
        )
        return {"ok": True, "results": results, "summary": snapshot()["last_run_text"]}
    finally:
        with _lock:
            _state["running"] = False
            _state["running_since"] = None


def allow_browser_attempt(account_id: str) -> bool:
    """浏览器刷新很重，同账号 30 分钟内只试一次。"""
    now = time.time()
    if now - _LAST_BROWSER.get(account_id, 0.0) < _BROWSER_COOLDOWN:
        return False
    _LAST_BROWSER[account_id] = now
    return True


async def silent_browser_keepalive_loop() -> None:
    """真实浏览器扩展静默保活：定时通知扩展在后台无感知刷新一次 PG，并只更新号池已有账号。"""
    from aistudio_api.infrastructure.browser import extension_bridge
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    await asyncio.sleep(30.0)
    while True:
        cfg = get_configured_cookie_keepalive()
        mode = str(cfg.get("browser_mode") or "hidden")
        interval = max(3.0, float(cfg.get("browser_interval_minutes", 10) or 10))
        if not cfg.get("enabled", True) or mode == "off":
            await asyncio.sleep(120.0)
            continue
        try:
            if extension_bridge.is_connected():
                res = await extension_bridge.request_refresh(
                    force_tab=False,
                    reason="silent_keepalive",
                    timeout=18.0,
                )
                logger.info(
                    "扩展无感知刷新: ok=%s, updated=%s, needs_login=%s",
                    res.get("ok"),
                    res.get("updated_count"),
                    res.get("needs_login"),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("扩展无感知保活异常: %s", exc)
        await asyncio.sleep(interval * 60.0)


async def bootstrap_browser_cookies_on_startup() -> dict[str, Any]:
    """启动时若浏览器扩展在线则触发一次无感知 PG 刷新，并对启用账号做轻量轮换自检。"""
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        compute_session_anchor,
        load_cookies_from_auth_file,
    )
    from aistudio_api.infrastructure.browser import extension_bridge

    service = runtime_state.account_service
    if service is None:
        return {"ok": False, "reason": "no_service"}

    synced_from_browser = 0
    if extension_bridge.is_connected():
        ext_res = await extension_bridge.request_refresh(
            force_tab=False,
            reason="startup",
            timeout=15.0,
        )
        synced_from_browser = int(ext_res.get("updated_count") or 0)

    # 对当前启用的账号做一次轻量续期（按 anchor 去重，避免子账号重复请求）
    accounts = [
        acc
        for acc in service.list_accounts()
        if acc.enabled and not getattr(acc, "needs_verification", False)
    ]
    seen_anchors: set[str] = set()
    targets: list[str] = []
    for acc in accounts:
        apath = service.get_account_auth_path(acc.id)
        cdict = load_cookies_from_auth_file(apath) if apath else {}
        anchor = compute_session_anchor(cdict) if cdict else ""
        if anchor:
            if anchor in seen_anchors:
                continue
            seen_anchors.add(anchor)
        targets.append(acc.id)

    res = (
        await refresh_all(reason="startup", only_ids=targets)
        if targets
        else {"ok": True, "results": {}}
    )
    return {
        "ok": True,
        "synced_from_browser": synced_from_browser,
        "refreshed": len(targets),
        "refresh_result": res,
    }


async def keepalive_loop() -> None:
    """后台保活循环：动态读取间隔配置，按用户设定的分钟数定时调用 refresh_all()。"""
    import contextlib

    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_cookie_keepalive,
    )

    cfg = get_configured_cookie_keepalive()
    if cfg.get("enabled", True):
        interval = max(60.0, float(cfg.get("interval_minutes", 5)) * 60.0)
        logger.info("Cookie 自动保活已启动: 每 %.0f 分钟续期一次", interval / 60)
        await asyncio.sleep(3.0)
        try:
            boot = await bootstrap_browser_cookies_on_startup()
            logger.info(
                "启动 Cookie 自检/续期完成: 浏览器直读同步=%d, 续期组数=%d",
                boot.get("synced_from_browser", 0),
                boot.get("refreshed", 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("启动 Cookie 自检/续期异常: %s", exc)
    else:
        logger.info("Cookie 自动保活当前处于关闭状态（可在控制台随时开启）")

    wake = _get_keepalive_wake()
    while True:
        cfg = get_configured_cookie_keepalive()
        enabled = bool(cfg.get("enabled", True))
        interval = max(60.0, float(cfg.get("interval_minutes", 5)) * 60.0)
        wake.clear()
        woken = False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=interval if enabled else 120.0)
            woken = True
        if woken:
            # 配置刚变更：按新的间隔重新计时，不立即误触发额外一次刷新
            continue
        cfg = get_configured_cookie_keepalive()
        if not cfg.get("enabled", True):
            continue
        try:
            await refresh_all(reason="keepalive")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Cookie 保活循环异常: %s", exc)


__all__ = [
    "keepalive_loop",
    "notify_config_changed",
    "record_account",
    "refresh_account",
    "refresh_all",
    "silent_browser_keepalive_loop",
    "snapshot",
]
