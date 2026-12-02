"""用真浏览器给账号续期 Cookie。

为什么需要它：Google 的 AI Studio 会话一旦整体失效（`__Secure-1PSIDTS` 过期/被判废），
靠 `RotateCookies` 这类接口续不回来——只有**浏览器里真正加载一次页面**，
Google 才会下发一整套新的登录 Cookie（用户在浏览器里刷新一下就能用，就是这个原因）。

本模块用 Playwright 驱动本机的 Edge/Chrome，为每个账号维护一个持久化 profile：

1. ``open_login_window(account_id)``：弹出有界面的浏览器，用户在里面登录一次；
   登录成功后把 Cookie 抓出来回写账号（之后这个 profile 就代表该账号）；
2. ``refresh_via_browser(account_id)``：无头打开 AI Studio 首页，让 Google 下发新 Cookie，
   抓取并回写；检测到被踢回登录页时返回 ``needs_login=True``。

Cookie 只在本地使用，不回传任何第三方。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("browser.session")

_AI_STUDIO_URL = "https://aistudio.google.com/"
_PROFILE_ROOT_NAME = "browser_profiles"
_lock = asyncio.Lock()
_tasks: dict[str, dict[str, Any]] = {}
_background: set[asyncio.Task] = set()


def task_status(account_id: str) -> dict[str, Any]:
    """查询某个账号的浏览器登录/刷新任务状态（供控制台轮询）。"""
    return dict(_tasks.get(account_id) or {"running": False})


def start_login_task(account_id: str, *, wait_seconds: float = 240.0) -> dict[str, Any]:
    """后台弹出登录窗口，避免前端请求被长任务拖到超时。"""
    if (_tasks.get(account_id) or {}).get("running"):
        return {"started": False, "error": "该账号已有浏览器任务在进行中"}
    _tasks[account_id] = {"running": True, "kind": "login", "started_at": time.time()}

    async def _run() -> None:
        try:
            result = await open_login_window(account_id, wait_seconds=wait_seconds)
            _tasks[account_id] = {
                "running": False,
                "kind": "login",
                "finished_at": time.time(),
                **{k: result.get(k) for k in ("ok", "needs_login", "status", "url", "count", "logged_in", "error")},
            }
        except Exception as exc:  # pragma: no cover - 任务异常要落到状态里
            _tasks[account_id] = {
                "running": False,
                "kind": "login",
                "finished_at": time.time(),
                "ok": False,
                "error": str(exc),
            }

    task = asyncio.create_task(_run())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"started": True, "wait_seconds": wait_seconds}


def _profiles_root() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _PROFILE_ROOT_NAME


def profile_dir(account_id: str) -> Path:
    path = _profiles_root() / account_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _playwright_available() -> tuple[bool, str]:
    try:
        import playwright  # noqa: F401
    except Exception as exc:  # pragma: no cover - 依赖缺失时给用户明确提示
        return False, f"未安装 playwright（{exc}）"
    return True, ""


def _launch_kwargs(hidden: bool = False) -> dict[str, Any]:
    """优先用本机已装的 Edge/Chrome，省去下载 Chromium。

    ``hidden=True``：开有头窗口但挪到屏幕外（用户看不到、也不会抢焦点），
    这样页面里 Google 的 JS 才会真正执行、下发新的滚动凭据。
    """
    args = ["--no-first-run", "--no-default-browser-check"]
    if hidden:
        args += [
            "--window-position=-32000,-32000",
            "--window-size=1024,768",
            "--disable-features=Translate,MediaRouter",
        ]
    return {"channel": "msedge", "args": args}


_ACCOUNT_DOMAIN_COOKIES = {
    "LSID",
    "__Host-1PLSID",
    "__Host-3PLSID",
    "ACCOUNT_CHOOSER",
}

_NON_HTTPONLY_COOKIES = {
    "SID",
    "APISID",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SIDCC",
}

_SAMESITE_NONE_COOKIES = {
    "__Secure-3PSID",
    "__Secure-3PAPISID",
    "__Secure-3PSIDTS",
    "__Secure-3PSIDCC",
    "__Secure-3PSIDRTS",
    "NID",
}


def _cookie_domain(name: str) -> str:
    """LSID 这类持久登录凭据属于 accounts.google.com 域，注入时必须还原域名。"""
    if name in _ACCOUNT_DOMAIN_COOKIES or name.startswith("__Host-"):
        return "accounts.google.com"
    return ".google.com"


def _to_playwright_cookies(
    cookies: dict[str, str],
    *,
    domains: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """构造注入 Playwright 的持久化 Cookie（必须带 expires，否则重启 profile 会被清空）。"""
    expires_long = time.time() + 180 * 86400
    items: list[dict[str, Any]] = []
    for name, value in cookies.items():
        if not value:
            continue
        domain = (domains or {}).get(name) or _cookie_domain(name)
        items.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "expires": expires_long,
                "secure": True,
                "httpOnly": name not in _NON_HTTPONLY_COOKIES,
                "sameSite": "None"
                if (name in _SAMESITE_NONE_COOKIES or name.startswith("__Secure"))
                else "Lax",
            }
        )
    return items


def _looks_logged_out(url: str) -> bool:
    """判断当前页面是不是「未登录」形态。"""
    lowered = (url or "").lower()
    if "servicelogin" in lowered or "accounts.google.com" in lowered:
        return True
    # /welcome 是 AI Studio 的欢迎/引导页：只有未登录或首次进入才会停在这里
    return lowered.rstrip("/").endswith("/welcome")


def _extract_google_cookies(cookies: list[dict[str, Any]]) -> dict[str, str]:
    from aistudio_api.infrastructure.browser.browser_cookies import GOOGLE_COOKIE_NAMES

    result: dict[str, str] = {}
    for item in cookies:
        name = str(item.get("name") or "")
        if name not in GOOGLE_COOKIE_NAMES:
            continue
        value = str(item.get("value") or "")
        if not value:
            continue
        domain = str(item.get("domain") or "")
        if name in result and domain.startswith("aistudio"):
            result[name] = value
        else:
            result.setdefault(name, value)
    return result


def _extract_google_storage_items(cookies: list[dict[str, Any]]) -> list[dict[str, str]]:
    """提取带 domain 的 Google Cookie 列表（供首次登录落盘保留 accounts.google.com 域）。"""
    from aistudio_api.infrastructure.browser.browser_cookies import GOOGLE_COOKIE_NAMES

    by_key: dict[tuple[str, str], dict[str, str]] = {}
    for item in cookies:
        name = str(item.get("name") or "")
        if name not in GOOGLE_COOKIE_NAMES:
            continue
        value = str(item.get("value") or "")
        if not value:
            continue
        domain = str(item.get("domain") or _cookie_domain(name))
        by_key[(name, domain)] = {"name": name, "value": value, "domain": domain}
    return list(by_key.values())


async def _drive_browser(
    account_id: str,
    *,
    headless: bool,
    cookies: dict[str, str],
    wait_seconds: float,
    wait_for_login: bool,
    hidden: bool = False,
) -> dict[str, Any]:
    """打开浏览器 → 访问 AI Studio → 读回 Cookie。"""
    ok, reason = _playwright_available()
    if not ok:
        return {"ok": False, "error": reason, "needs_login": False}

    from playwright.async_api import async_playwright

    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
    )
    from aistudio_api.infrastructure.browser.browser_cookies import (
        pick_profile_with_login,
    )

    user_dir = profile_dir(account_id)
    seeded = dict(cookies)
    auth_user = "0"
    from aistudio_api.api.state import runtime_state

    service = runtime_state.account_service
    acc_meta = service.get_account(account_id) if service else None
    if acc_meta and getattr(acc_meta, "auth_user", None):
        auth_user = str(acc_meta.auth_user)
    if not seeded:
        # profile 里已有登录态就直接用；否则用账号当前的 Cookie 打底
        auth_path = (
            service.get_account_auth_path(account_id) if service else None
        )
        if auth_path:
            seeded = load_cookies_from_auth_file(auth_path)

    target_url = (
        f"https://aistudio.google.com/u/{auth_user}/prompts/new_chat"
        if auth_user and auth_user != "0"
        else "https://aistudio.google.com/prompts/new_chat"
    )

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(user_dir),
            headless=headless,
            locale="zh-CN",
            **_launch_kwargs(hidden=hidden),
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            # 只有未进入手动登录、且确实有外部种子时才注入；
            # 若 profile 内已有真实登录过的新凭据，优先保留 profile 里的新凭据（避免旧 auth.json 覆盖掉它）
            existing_jar = _extract_google_cookies(await context.cookies())
            if seeded and not (wait_for_login and existing_jar.get("SID") and existing_jar.get("SAPISID")):
                if not existing_jar.get("SID") or not existing_jar.get("SAPISID"):
                    await context.add_cookies(_to_playwright_cookies(seeded))
            seed_psidts = seeded.get("__Secure-1PSIDTS", "")
            resp = await page.goto(
                target_url, wait_until="domcontentloaded", timeout=60000
            )
            status = resp.status if resp else None
            deadline = time.time() + wait_seconds
            logged_in = False
            jar: dict[str, str] = {}
            while time.time() < deadline:
                await page.wait_for_timeout(1500)
                jar = _extract_google_cookies(await context.cookies())
                has_core = bool(jar.get("SID") and jar.get("SAPISID"))
                if not _looks_logged_out(page.url) and has_core:
                    logged_in = True
                    # 刷新场景：首次确认登录后再多等 3 秒让前端 JS 发出 RotateCookies / Set-Cookie
                    if not wait_for_login:
                        await page.wait_for_timeout(3000)
                    break
                if wait_for_login and logged_in:
                    break
            jar = _extract_google_cookies(await context.cookies())
            current_url = page.url
            psidts_changed = bool(
                jar.get("__Secure-1PSIDTS")
                and jar.get("__Secure-1PSIDTS") != seed_psidts
            )
        finally:
            await context.close()

    needs_login = _looks_logged_out(current_url) or not (
        jar.get("SID") and jar.get("SAPISID")
    )
    if needs_login:
        logged_in = False
    if needs_login and wait_for_login:
        # 人工登录也没成功时，尝试兜底：本机其它浏览器 profile 里若有登录态直接借用
        external, prof = pick_profile_with_login()
        if external:
            jar = external
            needs_login = False
            logger.info("登录窗口未完成，改用本机 %s 的登录态", prof)
    return {
        "ok": not needs_login,
        "needs_login": needs_login,
        "status": status,
        "url": current_url,
        "cookies": jar,
        "count": len(jar),
        "logged_in": logged_in,
        "psidts_changed": psidts_changed,
        "profile": str(user_dir),
    }


def _persist(account_id: str, cookies: dict[str, str], *, rotated_at: float | None = None) -> list[str]:
    """把浏览器里拿到的 Cookie 回写到账号（含同源 u/N 兄弟账号）。"""
    from aistudio_api.api.state import runtime_state

    service = runtime_state.account_service
    if service is None or not cookies:
        return []
    try:
        return service.update_account_cookies(
            account_id=account_id,
            new_cookies=cookies,
            rotated_at=rotated_at or time.time(),
        )
    except Exception as exc:  # pragma: no cover - 回写失败要报给调用方
        logger.warning("回写浏览器 Cookie 失败: %s", exc)
        return []


def _browser_mode() -> str:
    """读取配置：hidden（默认，屏幕外窗口）/ headless / off。"""
    try:
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_cookie_keepalive,
        )

        mode = str(get_configured_cookie_keepalive().get("browser_mode") or "hidden")
    except Exception:
        mode = "hidden"
    return mode if mode in ("hidden", "headless", "off") else "hidden"


async def refresh_via_browser(
    account_id: str,
    *,
    wait_seconds: float = 12.0,
    silent: bool = True,
) -> dict[str, Any]:
    """静默刷新：默认用「屏幕外窗口」加载页面，让 Google 下发新 Cookie 并回写。

    ``silent=True`` 时窗口挪到屏幕外、不抢焦点，用户看不到；
    若该环境起不了有头窗口（无桌面会话），自动回退无头模式。
    """
    mode = _browser_mode()
    if mode == "off":
        return {"ok": False, "skipped": "browser_mode=off", "needs_login": False}
    async with _lock:
        before = _current_cookies(account_id)
        result: dict[str, Any] = {}
        if mode == "hidden" and silent:
            try:
                result = await asyncio.wait_for(
                    _drive_browser(
                        account_id,
                        headless=False,
                        cookies=before,
                        wait_seconds=wait_seconds,
                        wait_for_login=False,
                        hidden=True,
                    ),
                    timeout=wait_seconds + 45,
                )
                result["mode"] = "hidden"
            except Exception as exc:
                logger.info("屏幕外窗口不可用，回退无头模式: %s", exc)
                result = {}
        if not result:
            try:
                result = await asyncio.wait_for(
                    _drive_browser(
                        account_id,
                        headless=True,
                        cookies=before,
                        wait_seconds=wait_seconds,
                        wait_for_login=False,
                    ),
                    timeout=wait_seconds + 45,
                )
                result["mode"] = "headless"
            except TimeoutError:
                return {
                    "ok": False,
                    "needs_login": False,
                    "error": "浏览器刷新超时",
                    "cookies": {},
                }
        if not result.get("ok"):
            logger.warning(
                "浏览器刷新未能登录: account=%s, url=%s", account_id, result.get("url")
            )
            return result
        new_cookies = {k: v for k, v in (result.get("cookies") or {}).items() if v}
        updated = _persist(account_id, new_cookies)
        if updated:
            # 同步清理被浏览器刷新的账号及其同源兄弟账号的冷却/失效标记
            from aistudio_api.api.state import runtime_state

            if runtime_state.rotator is not None:
                for aid in {account_id, *updated}:
                    runtime_state.rotator.clear_cooldown(aid)
        changed = {k: v for k, v in new_cookies.items() if before.get(k) != v}
        result.update(
            {
                "changed": len(changed),
                "changed_names": sorted(changed)[:10],
                "updated_accounts": updated,
            }
        )
        logger.info(
            "浏览器刷新成功: account=%s, 抓取 %d 项, 变化 %d 项",
            account_id,
            len(new_cookies),
            len(changed),
        )
        return result


async def open_login_window(
    account_id: str,
    *,
    wait_seconds: float = 180.0,
) -> dict[str, Any]:
    """弹出有界面的浏览器让用户登录一次，成功后自动回写 Cookie。"""
    async with _lock:
        before = _current_cookies(account_id)
        result = await _drive_browser(
            account_id,
            headless=False,
            cookies=before,
            wait_seconds=wait_seconds,
            wait_for_login=True,
        )
        new_cookies = {k: v for k, v in (result.get("cookies") or {}).items() if v}
        if result.get("ok") and new_cookies:
            updated = _persist(account_id, new_cookies)
            result["updated_accounts"] = updated
            from aistudio_api.api.state import runtime_state

            if runtime_state.rotator is not None:
                for aid in {account_id, *updated}:
                    runtime_state.rotator.clear_cooldown(aid)
            logger.info("浏览器登录完成并回写: account=%s, 同步=%d", account_id, len(updated))
        return result


def _current_cookies(account_id: str) -> dict[str, str]:
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
    )

    service = runtime_state.account_service
    if service is None:
        return {}
    auth_path = service.get_account_auth_path(account_id)
    return load_cookies_from_auth_file(auth_path) if auth_path else {}


def has_profile(account_id: str) -> bool:
    path = _profiles_root() / account_id
    return path.is_dir() and any(path.iterdir())


__all__ = [
    "has_profile",
    "open_login_window",
    "profile_dir",
    "refresh_via_browser",
    "start_login_task",
    "task_status",
]
