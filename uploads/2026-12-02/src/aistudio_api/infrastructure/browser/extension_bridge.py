"""浏览器扩展桥接与多浏览器/多配置文件管理（替代会触发 Google 安全拦截的 Playwright）。

核心职责：
1. 支持同时连接多个浏览器（Chrome / Edge）及同一浏览器的多个配置文件（Profile 1/2/3...），
   突破单浏览器最多登录 10 个 Google 账号的限制；不同浏览器会话各自归属独立 Cookie 凭证组。
2. 接收扩展采集的 Google PG Cookie：
   - 常规同步与刷新（/pool/extension/sync）严格「只更新号池已有账号」；
   - 一键导入（/pool/extension/import-all）全量探活 u/0..u/N，已有更新、未入池新建。
3. 扫描本机 Chrome / Edge 中已安装本扩展的配置文件，支持 Web 前台开关是否自动启动对应浏览器。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

logger = get_logger("browser.extension")

EXTENSION_ID = "pofkahaefknkpngnlamncaghpekkdola"
PG_URL = "https://aistudio.google.com/prompts/new_chat"
_PREFS_FILENAME = "launcher_prefs.json"
_INSTANCES_FILENAME = "browser_instances.json"

_state: dict[str, Any] = {
    "last_seen_at": None,
    "extension_version": None,
    "browser_hint": None,
    "last_sync_at": None,
    "last_sync_result": None,
}
# 按 instance_id 独立追踪每个浏览器/配置文件实例，避免多浏览器抢同一条指令
_instances: dict[str, dict[str, Any]] = {}
_pending_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}


def _prefs_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _PREFS_FILENAME


def _instances_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _INSTANCES_FILENAME


def load_launcher_prefs() -> dict[str, Any]:
    """读取启动确认、浏览器偏好、禁用自动拉起列表与浏览器别名。"""
    path = _prefs_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_launcher_prefs(prefs: dict[str, Any]) -> dict[str, Any]:
    """保存用户偏好到 data/launcher_prefs.json。"""
    path = _prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_launcher_prefs()
    merged = {**current, **prefs, "extension_id": EXTENSION_ID}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return merged


def _load_instance_records() -> dict[str, dict[str, Any]]:
    path = _instances_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_instance_records(records: dict[str, dict[str, Any]]) -> None:
    path = _instances_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _record_instance_binding(
    *,
    instance_id: str | None,
    browser_hint: str | None,
    browser_label: str | None,
    cookie_ids: set[str],
    account_ids: list[str],
    anchor: str,
) -> None:
    iid = (instance_id or "default").strip() or "default"
    records = _load_instance_records()
    cur = dict(records.get(iid) or {})
    prev_cids = set(cur.get("cookie_ids") or [])
    prev_aids = set(cur.get("account_ids") or [])
    prev_anchors = set(cur.get("anchors") or [])
    if cookie_ids:
        prev_cids.update(c for c in cookie_ids if c)
    if account_ids:
        prev_aids.update(a for a in account_ids if a)
    if anchor:
        prev_anchors.add(anchor)
    cur.update(
        {
            "instance_id": iid,
            "browser_hint": browser_hint or cur.get("browser_hint") or "edge",
            "browser_label": browser_label or cur.get("browser_label") or "浏览器",
            "cookie_ids": sorted(prev_cids),
            "account_ids": sorted(prev_aids),
            "anchors": sorted(prev_anchors),
            "last_sync_at": time.time(),
        }
    )
    records[iid] = cur
    # 新版独立浏览器实例上线后，从历史遗留的 "default" 占位记录中清理已归属的账号与凭据组
    if iid != "default" and isinstance(records.get("default"), dict):
        legacy = records["default"]
        rem_cids = [c for c in (legacy.get("cookie_ids") or []) if c not in prev_cids]
        rem_aids = [a for a in (legacy.get("account_ids") or []) if a not in prev_aids]
        rem_ancs = [x for x in (legacy.get("anchors") or []) if x not in prev_anchors]
        if rem_cids or rem_aids:
            legacy["cookie_ids"] = rem_cids
            legacy["account_ids"] = rem_aids
            legacy["anchors"] = rem_ancs
        else:
            records.pop("default", None)
    with contextlib.suppress(Exception):
        _save_instance_records(records)


def _ensure_instance(
    instance_id: str | None = None,
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    iid = (instance_id or "default").strip() or "default"
    inst = _instances.get(iid)
    if inst is None:
        inst = {
            "instance_id": iid,
            "last_seen_at": None,
            "extension_version": None,
            "browser_hint": None,
            "browser_label": None,
            "pending_command": None,
            "config_updated": False,
            "wait_event": asyncio.Event(),
        }
        _instances[iid] = inst
    inst["last_seen_at"] = time.time()
    if version:
        inst["extension_version"] = version
    if browser_hint:
        inst["browser_hint"] = browser_hint
    if browser_label:
        inst["browser_label"] = browser_label
    return inst


def mark_extension_seen(
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> None:
    _state["last_seen_at"] = time.time()
    if version:
        _state["extension_version"] = version
    if browser_hint:
        _state["browser_hint"] = browser_hint
    _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
    )


def notify_config_changed() -> None:
    """通知所有在线扩展实例立即按新推送间隔重建定时器。"""
    for inst in _instances.values():
        inst["config_updated"] = True
        ev = inst.get("wait_event")
        if isinstance(ev, asyncio.Event):
            ev.set()


def is_connected(*, max_age_seconds: float = 90.0) -> bool:
    now = time.time()
    for inst in _instances.values():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            return True
    last_seen = _state.get("last_seen_at")
    if isinstance(last_seen, (int, float)):
        return (now - float(last_seen)) <= max_age_seconds
    return False


def get_connected_instances(*, max_age_seconds: float = 90.0) -> list[dict[str, Any]]:
    now = time.time()
    rows: list[dict[str, Any]] = []
    for iid, inst in _instances.items():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            rows.append(
                {
                    "instance_id": iid,
                    "browser_hint": inst.get("browser_hint"),
                    "browser_label": inst.get("browser_label"),
                    "extension_version": inst.get("extension_version"),
                    "last_seen_age_seconds": round(now - float(ts), 1),
                }
            )
    return rows


def get_status() -> dict[str, Any]:
    prefs = load_launcher_prefs()
    last_seen = _state.get("last_seen_at")
    connected_list = get_connected_instances()
    return {
        "connected": is_connected(),
        "connected_count": len(connected_list),
        "connected_instances": connected_list,
        "last_seen_at": last_seen,
        "last_seen_age_seconds": (
            round(time.time() - float(last_seen), 1)
            if isinstance(last_seen, (int, float))
            else None
        ),
        "extension_id": EXTENSION_ID,
        "extension_version": _state.get("extension_version"),
        "browser_hint": _state.get("browser_hint"),
        "last_sync_at": _state.get("last_sync_at"),
        "last_sync_result": _state.get("last_sync_result"),
        "consent": prefs.get("consent"),
        "preferred_browser": prefs.get("browser"),
        "pg_url": PG_URL,
    }


async def wait_for_command(
    *,
    timeout: float = 25.0,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """扩展后台长轮询接口：按 instance_id 分发刷新/配置更新指令。"""
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    inst = _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
    )

    def _pop_payload() -> dict[str, Any] | None:
        cfg_flag = bool(inst.get("config_updated"))
        pending = inst.get("pending_command")
        if isinstance(pending, dict):
            inst["pending_command"] = None
            inst["config_updated"] = False
            return {"refresh_requested": True, "config_updated": cfg_flag, **pending}
        if cfg_flag:
            inst["config_updated"] = False
            return {"refresh_requested": False, "config_updated": True}
        return None

    immediate = _pop_payload()
    if immediate is not None:
        return immediate

    ev: asyncio.Event = inst["wait_event"]
    ev.clear()
    clamped = max(1.0, min(55.0, float(timeout)))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(ev.wait(), timeout=clamped)

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    woken = _pop_payload()
    if woken is not None:
        return woken
    return {"refresh_requested": False, "config_updated": False}


def _resolve_pending(request_id: str | None, result: dict[str, Any]) -> None:
    if request_id and request_id in _pending_futures:
        fut = _pending_futures.pop(request_id, None)
        if fut is not None and not fut.done():
            fut.set_result(result)
    elif result.get("ok") and _pending_futures:
        for rid in list(_pending_futures):
            fut = _pending_futures.pop(rid, None)
            if fut is not None and not fut.done():
                fut.set_result(result)


def report_from_extension(
    *,
    request_id: str | None = None,
    ok: bool = False,
    logged_in: bool = False,
    message: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    payload = {
        "ok": ok,
        "via": "extension",
        "needs_login": not logged_in,
        "logged_in": logged_in,
        "error": message or ("当前浏览器未登录 Google AI Studio" if not logged_in else None),
        "updated_count": 0,
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = payload
    _resolve_pending(request_id, payload)
    return payload


async def sync_pool_cookies_only(
    cookies_payload: object,
    *,
    runtime_state: RuntimeState,
    reason: str = "extension",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """将浏览器扩展推来的 Cookie 仅用于更新账号池中已有的账号（绝不自动新建账号）。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        compute_session_anchor,
        load_cookies_from_auth_file,
        parse_cookie_string,
        probe_account_emails_map,
    )

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    service = runtime_state.account_service
    if service is None:
        return {"ok": False, "error": "账号服务未初始化", "updated_count": 0}

    storage_state = parse_cookie_string(cookies_payload)
    cookie_list = storage_state.get("cookies")
    if not isinstance(cookie_list, list) or not cookie_list:
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": "未解析到有效 Google PG Cookie",
        }
        _resolve_pending(request_id, res)
        return res

    cookie_dict = {
        str(item.get("name") or ""): str(item.get("value") or "")
        for item in cookie_list
        if isinstance(item, dict) and item.get("name") and item.get("value")
    }
    check = check_login_cookies(cookie_dict)
    if not check.get("ok"):
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": "缺少核心登录 Cookie: " + "、".join(check.get("missing") or []),
        }
        _resolve_pending(request_id, res)
        return res

    existing_accounts = service.list_accounts()
    if not existing_accounts:
        res = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            "matched_accounts": [],
            "skipped_unmatched": True,
            "message": "号池当前为空，扩展同步遵循「只更新号池已有账号」，未自动建号",
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res
        _resolve_pending(request_id, res)
        return res

    anchor = compute_session_anchor(cookie_dict)
    matched_accounts = []
    if anchor:
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if apath is not None and compute_session_anchor(load_cookies_from_auth_file(apath)) == anchor:
                matched_accounts.append(acc)

    if not matched_accounts and any(acc.email for acc in existing_accounts):
        try:
            emails_map = await probe_account_emails_map(cookie_dict, auth_user="0")
        except Exception:
            emails_map = {}
        email_to_auth_user = {
            em.strip().lower(): str(u_idx)
            for u_idx, em in emails_map.items()
            if em and "@" in em
        }
        if email_to_auth_user:
            for acc in existing_accounts:
                acc_email = (acc.email or "").strip().lower()
                if acc_email and acc_email in email_to_auth_user:
                    matched_accounts.append(acc)

    if not matched_accounts:
        res = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            "matched_accounts": [],
            "skipped_unmatched": True,
            "message": "该浏览器登录账号不在号池中，未自动新增（点「一键导入所有 Cookie」可加入）",
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res
        _resolve_pending(request_id, res)
        return res

    now_ts = time.time()
    all_synced_ids: list[str] = []
    changed_ids: list[str] = []
    seen_targets: set[str] = set()
    matched_cookie_ids: set[str] = set()

    for acc in matched_accounts:
        if acc.cookie_id:
            matched_cookie_ids.add(acc.cookie_id)
        if acc.id in seen_targets:
            continue
        changed = service.update_account_cookies(
            account_id=acc.id,
            new_cookies=cookie_dict,
            rotated_at=now_ts,
        )
        changed_ids.extend(changed)
        seen_targets.add(acc.id)
        all_synced_ids.append(acc.id)
        for cid in changed:
            seen_targets.add(cid)
            if cid not in all_synced_ids:
                all_synced_ids.append(cid)

    client = runtime_state.client
    if client is not None and client.session is not None and client.session.active_context is not None:
        active_file = str(client.session.active_context.auth_file or "")
        if any(aid in active_file for aid in all_synced_ids):
            client.session.active_context.cookies.update(cookie_dict)

    # 仅在账号当前确实处于失效或冷却态时才清除冷却，避免 Cookie 微调时刷屏
    if runtime_state.rotator is not None:
        for aid in all_synced_ids:
            st = runtime_state.rotator.get_account_stats(aid)
            if st is not None and (st.session_expired or st.get_cooldown_remaining() > 0):
                runtime_state.rotator.clear_cooldown(aid)

    for aid in all_synced_ids:
        cookie_keepalive.record_account(
            aid,
            ok=True,
            changed=aid in changed_ids,
            status=200,
            note=f"扩展同步 ({browser_label or browser_hint or 'browser'} · {reason})",
        )

    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=matched_cookie_ids,
        account_ids=all_synced_ids,
        anchor=anchor,
    )

    matched_rows = [
        {"id": acc.id, "name": acc.name, "email": acc.email}
        for acc in existing_accounts
        if acc.id in set(all_synced_ids)
    ]
    res = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "needs_login": False,
        "update_only": True,
        "updated_count": len(all_synced_ids),
        "changed": len(changed_ids),
        "changed_count": len(changed_ids),
        "matched_accounts": matched_rows,
        "skipped_unmatched": False,
        "message": f"已通过 {browser_label or browser_hint or '浏览器'} 扩展同步更新 {len(all_synced_ids)} 个号池账号",
    }
    _state["last_sync_at"] = now_ts
    _state["last_sync_result"] = res
    if changed_ids or reason not in ("alarm", "cookie-changed", "pg-tab-loaded"):
        logger.info(
            "浏览器扩展同步完成(%s / %s): 匹配号池=%d, 实际变更=%d",
            browser_label or browser_hint or "browser",
            reason,
            len(all_synced_ids),
            len(changed_ids),
        )
    _resolve_pending(request_id, res)
    return res


async def import_all_from_extension(
    stores_payload: object,
    *,
    runtime_state: RuntimeState,
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "import_all",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """一键导入当前真实浏览器中全部已登录的 Google PG Cookie（支持 u/0..u/N 多登自动识别）。"""
    import secrets

    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.account.cookie_parser import (
        check_login_cookies,
        compute_session_anchor,
        load_cookies_from_auth_file,
        parse_cookie_string,
        probe_google_accounts_infinite,
    )

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    service = runtime_state.account_service
    if service is None:
        return {"ok": False, "error": "账号服务未初始化", "imported_count": 0, "updated_count": 0}

    raw_stores: list[object]
    if isinstance(stores_payload, list) and stores_payload and isinstance(stores_payload[0], list):
        raw_stores = list(stores_payload)
    else:
        raw_stores = [stores_payload]

    prefix = (name_prefix or "Google Account").strip() or "Google Account"
    target_group = (group or "default").strip() or "default"
    had_active = service.get_active_account() is not None

    imported_rows: list[dict[str, object]] = []
    updated_ids: set[str] = set()
    imported_ids: set[str] = set()
    seen_anchors: set[str] = set()
    used_cookie_ids: set[str] = set()
    last_anchor = ""

    for store_idx, block in enumerate(raw_stores, start=1):
        storage_state = parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name") and item.get("value")
        }
        if not check_login_cookies(cookie_dict).get("ok"):
            continue
        anchor = compute_session_anchor(cookie_dict)
        if anchor and anchor in seen_anchors:
            continue
        if anchor:
            seen_anchors.add(anchor)
            last_anchor = anchor

        try:
            probed = await probe_google_accounts_infinite(cookie_dict, max_fails_in_a_row=3)
        except Exception:
            probed = []

        existing_accounts = service.list_accounts()
        anchor_map: dict[str, list[Any]] = {}
        email_map: dict[tuple[str, str], Any] = {}
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if apath is not None:
                acc_anchor = compute_session_anchor(load_cookies_from_auth_file(apath))
                if acc_anchor:
                    anchor_map.setdefault(acc_anchor, []).append(acc)
            if acc.email:
                email_map[(acc.email.strip().lower(), str(acc.auth_user or "0"))] = acc

        # 若该会话已属于某个已有凭据组（同 anchor 或同邮箱组），复用原 cookie_id，避免拆碎凭据组
        existing_cid = None
        if anchor and anchor in anchor_map:
            existing_cid = next((a.cookie_id for a in anchor_map[anchor] if a.cookie_id), None)
        cid = existing_cid or f"cookie_{secrets.token_hex(4)}"
        used_cookie_ids.add(cid)

        if probed:
            for item in probed:
                u_idx = str(item.get("auth_user") or "0")
                email = str(item.get("email") or "").strip().lower() or None
                tier = str(item.get("tier") or "Free")

                matched = None
                if email and (email, u_idx) in email_map:
                    matched = email_map[(email, u_idx)]
                elif anchor and anchor in anchor_map:
                    matched = next(
                        (a for a in anchor_map[anchor] if str(a.auth_user or "0") == u_idx),
                        None,
                    )

                if matched is not None:
                    if matched.cookie_id:
                        used_cookie_ids.add(matched.cookie_id)
                    service.update_account_cookies(
                        account_id=matched.id,
                        new_cookies=cookie_dict,
                        rotated_at=time.time(),
                    )
                    if email and not matched.email:
                        service.update_account_email(matched.id, email)
                    if tier and (not matched.tier or matched.tier == "Free") and tier != "Free":
                        service.update_account_tier(matched.id, tier)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.clear_cooldown(matched.id)
                    cookie_keepalive.record_account(
                        matched.id, ok=True, changed=True, status=200, note="一键导入同步"
                    )
                    updated_ids.add(matched.id)
                    imported_rows.append(
                        {"id": matched.id, "name": matched.name, "email": matched.email, "verdict": "updated"}
                    )
                else:
                    acc_name = f"{prefix} (u/{u_idx})" if len(probed) > 1 else prefix
                    meta = service.save_account_from_cookies(
                        name=acc_name,
                        email=email,
                        storage_state=storage_state,
                        auth_user=u_idx,
                        cookie_id=cid,
                        tier=tier,
                        group=target_group,
                    )
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.add_account(meta.id)
                        runtime_state.rotator.clear_cooldown(meta.id)
                    cookie_keepalive.record_account(
                        meta.id, ok=True, changed=True, status=200, note="一键导入新增"
                    )
                    imported_ids.add(meta.id)
                    imported_rows.append(
                        {"id": meta.id, "name": meta.name, "email": meta.email, "verdict": "imported"}
                    )
        else:
            if anchor and anchor in anchor_map:
                target_acc = anchor_map[anchor][0]
                if target_acc.cookie_id:
                    used_cookie_ids.add(target_acc.cookie_id)
                synced = service.update_account_cookies(
                    account_id=target_acc.id,
                    new_cookies=cookie_dict,
                    rotated_at=time.time(),
                )
                for aid in {target_acc.id, *synced}:
                    updated_ids.add(aid)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.clear_cooldown(aid)
                    cookie_keepalive.record_account(
                        aid, ok=True, changed=True, status=200, note="一键导入同步"
                    )
                imported_rows.append(
                    {"id": target_acc.id, "name": target_acc.name, "email": target_acc.email, "verdict": "updated"}
                )
            else:
                meta = service.save_account_from_cookies(
                    name=f"{prefix} #{store_idx}",
                    email=None,
                    storage_state=storage_state,
                    auth_user="0",
                    cookie_id=cid,
                    tier="Free",
                    group=target_group,
                )
                if runtime_state.rotator is not None:
                    runtime_state.rotator.add_account(meta.id)
                    runtime_state.rotator.clear_cooldown(meta.id)
                imported_ids.add(meta.id)
                imported_rows.append(
                    {"id": meta.id, "name": meta.name, "email": None, "verdict": "imported"}
                )

    client = runtime_state.client
    if (
        imported_rows
        and not had_active
        and client is not None
        and client.session is not None
    ):
        with contextlib.suppress(Exception):
            await service.activate_account(str(imported_rows[0]["id"]), client.session)

    if not imported_rows:
        res = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "imported_count": 0,
            "updated_count": 0,
            "accounts": [],
            "error": "浏览器当前没有可用的 Google PG 登录 Cookie，请先在浏览器中登录 aistudio.google.com",
        }
        _resolve_pending(request_id, res)
        return res

    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=used_cookie_ids,
        account_ids=list(imported_ids | updated_ids),
        anchor=last_anchor,
    )

    res = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "imported_count": len(imported_ids),
        "updated_count": len(updated_ids),
        "total_count": len(imported_ids) + len(updated_ids),
        "accounts": imported_rows,
        "message": f"{browser_label or browser_hint or '浏览器'} 一键导入完成：新增 {len(imported_ids)} 个账号，更新 {len(updated_ids)} 个已有账号",
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = res
    logger.info(
        "扩展一键导入全部 Cookie 完成(%s / %s): 新增=%d, 更新=%d",
        browser_label or browser_hint or "browser",
        reason,
        len(imported_ids),
        len(updated_ids),
    )
    _resolve_pending(request_id, res)
    return res


async def request_refresh(
    *,
    account_id: str | None = None,
    instance_id: str | None = None,
    force_tab: bool = False,
    mode: str = "update_only",
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "manual",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """向已连接的浏览器扩展下发刷新或一键导入指令（支持多浏览器并发收集）。"""
    prefs = load_launcher_prefs()
    if prefs.get("consent") == "declined" and not is_connected():
        return {
            "ok": False,
            "via": "manual_only",
            "needs_login": False,
            "error": "当前处于手动导入模式（未安装浏览器扩展），请打开 Google PG 后用 Cookie-Editor 导出并导入",
        }
    active_instances = [
        inst
        for inst in _instances.values()
        if isinstance(inst.get("last_seen_at"), (int, float))
        and (time.time() - float(inst["last_seen_at"])) <= 90.0
    ]
    if not active_instances:
        return {
            "ok": False,
            "via": "extension_offline",
            "needs_login": False,
            "error": "未检测到已连接的浏览器扩展，请确认已在 Chrome/Edge 中打开浏览器并启用「AI Studio PG · Cookie 同步」扩展",
        }

    # 若指定了 instance_id，精准定向到对应浏览器；否则若指定了 account_id，匹配其所属 instance_id；否则广播全部在线实例
    target_instances = active_instances
    if instance_id:
        subset = [i for i in active_instances if i["instance_id"] == instance_id]
        if not subset:
            return {
                "ok": False,
                "via": "extension_offline",
                "needs_login": False,
                "error": "指定浏览器配置文件当前未连接扩展，请先打开该浏览器或刷新扩展后重试",
            }
        target_instances = subset
    elif account_id:
        records = _load_instance_records()
        matched_iids = {
            iid
            for iid, rec in records.items()
            if account_id in (rec.get("account_ids") or [])
        }
        if matched_iids:
            subset = [i for i in active_instances if i["instance_id"] in matched_iids]
            if subset:
                target_instances = subset

    loop = asyncio.get_running_loop()
    futs: list[asyncio.Future[dict[str, Any]]] = []
    for inst in target_instances:
        rid = f"ext_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        _pending_futures[rid] = fut
        futs.append(fut)
        inst["pending_command"] = {
            "request_id": rid,
            "account_id": account_id,
            "force_tab": force_tab,
            "mode": mode,
            "name_prefix": name_prefix,
            "group": group,
            "reason": reason,
            "created_at": time.time(),
        }
        ev = inst.get("wait_event")
        if isinstance(ev, asyncio.Event):
            ev.set()

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*futs, return_exceptions=True),
            timeout=timeout,
        )
    except TimeoutError:
        for fut in futs:
            if not fut.done():
                fut.cancel()
        # 清理超时的 future
        for rid in [k for k, v in _pending_futures.items() if v in futs]:
            _pending_futures.pop(rid, None)
        return {
            "ok": False,
            "via": "extension_timeout",
            "needs_login": False,
            "error": "等待浏览器扩展回传 Cookie 超时（请确认 Chrome/Edge 正在运行且扩展已开启）",
        }

    valid_results = [r for r in results if isinstance(r, dict)]
    ok_results = [r for r in valid_results if r.get("ok")]
    if not ok_results:
        first_err = valid_results[0] if valid_results else {}
        return {
            "ok": False,
            "via": "extension",
            "needs_login": any(bool(r.get("needs_login")) for r in valid_results),
            "error": first_err.get("error") or "浏览器扩展未返回有效凭据",
        }

    if mode == "import_all":
        total_imp = sum(int(r.get("imported_count") or 0) for r in ok_results)
        total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
        all_rows = []
        for r in ok_results:
            all_rows.extend(r.get("accounts") or [])
        return {
            "ok": True,
            "via": "extension",
            "imported_count": total_imp,
            "updated_count": total_upd,
            "accounts": all_rows,
            "message": f"已完成 {len(ok_results)} 个浏览器的全量导入：新增 {total_imp} 个，更新 {total_upd} 个",
        }

    total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
    total_chg = sum(int(r.get("changed_count") or r.get("changed") or 0) for r in ok_results)
    matched_all = []
    for r in ok_results:
        matched_all.extend(r.get("matched_accounts") or [])
    return {
        "ok": True,
        "via": "extension",
        "updated_count": total_upd,
        "changed": total_chg,
        "changed_count": total_chg,
        "matched_accounts": matched_all,
        "message": f"已通过 {len(ok_results)} 个浏览器同步更新 {total_upd} 个号池账号",
    }


def _browser_roots() -> list[tuple[str, str, Path]]:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    return [
        ("edge", "Microsoft Edge", local / "Microsoft" / "Edge" / "User Data"),
        ("chrome", "Google Chrome", local / "Google" / "Chrome" / "User Data"),
    ]


def find_real_browser_executable(preferred: str | None = None) -> str | None:
    """查找本机真实 Chrome / Edge 可执行文件路径（不带自动化标志）。"""
    prefs = load_launcher_prefs()
    choice = (preferred or str(prefs.get("browser") or "")).strip().lower()

    edge_candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
    ]
    chrome_candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
    ]
    ordered = (
        chrome_candidates + edge_candidates
        if choice == "chrome"
        else edge_candidates + chrome_candidates
    )
    for cand in ordered:
        if str(cand) and cand.is_file():
            return str(cand)
    return None


_INSTANCE_ID_RE = re.compile(r"br_[0-9a-f]{8,24}")


def _read_profile_instance_ids(profile_dir: Path) -> list[str]:
    """从浏览器配置文件的 Local Extension Settings 中读取该配置实际使用过的 instance_id。"""
    ext_storage_dir = profile_dir / "Local Extension Settings" / EXTENSION_ID
    if not ext_storage_dir.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    try:
        files = sorted(
            ext_storage_dir.iterdir(),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        )
    except Exception:
        return []
    for fp in files:
        if not fp.is_file():
            continue
        if fp.suffix.lower() not in (".log", ".ldb"):
            continue
        try:
            raw = fp.read_bytes().decode("utf-8", errors="ignore")
        except Exception:
            continue
        for match in _INSTANCE_ID_RE.findall(raw):
            if match not in seen:
                seen.add(match)
                found.append(match)
    return found


def discover_extension_profiles() -> list[dict[str, Any]]:
    """扫描本机 Edge / Chrome 所有配置文件，识别已安装本扩展的浏览器配置文件。"""
    prefs = load_launcher_prefs()
    disabled = {str(x) for x in (prefs.get("disabled_profiles") or []) if x}
    aliases = prefs.get("profile_aliases") if isinstance(prefs.get("profile_aliases"), dict) else {}

    found: list[dict[str, Any]] = []
    for b_type, b_name, root in _browser_roots():
        if not root.is_dir():
            continue
        info_cache: dict[str, Any] = {}
        ls = root / "Local State"
        if ls.is_file():
            with contextlib.suppress(Exception):
                info_cache = (
                    json.loads(ls.read_text(encoding="utf-8"))
                    .get("profile", {})
                    .get("info_cache", {})
                )
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name != "Default" and not entry.name.startswith("Profile "):
                continue
            has_ext = False
            ext_enabled = False
            for fname in ("Secure Preferences", "Preferences"):
                fp = entry / fname
                if not fp.is_file():
                    continue
                try:
                    pdata = json.loads(fp.read_text(encoding="utf-8"))
                    ext_cfg = (pdata.get("extensions") or {}).get("settings") or {}
                    if EXTENSION_ID in ext_cfg:
                        has_ext = True
                        cfg_entry = ext_cfg[EXTENSION_ID]
                        if isinstance(cfg_entry, dict):
                            state_val = cfg_entry.get("state")
                            dis_reasons = cfg_entry.get("disable_reasons")
                            ext_enabled = (state_val is None or state_val == 1) and not dis_reasons
                        break
                except Exception:
                    continue
            if not has_ext and (
                (entry / "Extensions" / EXTENSION_ID).exists()
                or (entry / "Local Extension Settings" / EXTENSION_ID).exists()
            ):
                has_ext = True
                ext_enabled = True

            if not has_ext:
                continue

            profile_key = f"{b_type}:{entry.name}"
            meta = info_cache.get(entry.name, {}) if isinstance(info_cache, dict) else {}
            prof_name = str(meta.get("name") or entry.name)
            short_browser = "Edge" if b_type == "edge" else "Chrome"
            default_display = f"{short_browser} · {prof_name}"
            display_name = str(aliases.get(profile_key) or default_display)

            found.append(
                {
                    "profile_key": profile_key,
                    "browser": b_type,
                    "browser_name": b_name,
                    "profile_dir": entry.name,
                    "profile_name": prof_name,
                    "display_name": display_name,
                    "gaia_email": str(meta.get("user_name") or ""),
                    "extension_installed": True,
                    "extension_enabled": ext_enabled,
                    "auto_launch": profile_key not in disabled,
                    "instance_ids": _read_profile_instance_ids(entry),
                }
            )
    return found


def get_browsers_overview(runtime_state: RuntimeState | None = None) -> dict[str, Any]:
    """汇总本机已装扩展的浏览器配置、在线实例以及每个浏览器名下的号池账号。"""
    profiles = discover_extension_profiles()
    iid_to_profile: dict[str, dict[str, Any]] = {}
    for prof in profiles:
        for pid in prof.get("instance_ids") or []:
            iid_to_profile[str(pid)] = prof

    records = _load_instance_records()
    connected_map = {c["instance_id"]: c for c in get_connected_instances()}

    service = runtime_state.account_service if runtime_state else None
    all_accounts = service.list_accounts() if service is not None else []
    acc_by_id = {a.id: a for a in all_accounts}

    cookie_id_to_browser: dict[str, str] = {}
    instances_view: list[dict[str, Any]] = []

    # 先处理真实独立 instance_id，最后才处理历史 legacy "default"，防止旧标签覆盖真实配置名
    ordered_records = sorted(records.items(), key=lambda kv: kv[0] == "default")
    for iid, rec in ordered_records:
        mapped_prof = iid_to_profile.get(iid)
        label = (
            str(mapped_prof["display_name"])
            if mapped_prof is not None
            else str(rec.get("browser_label") or rec.get("browser_hint") or "浏览器")
        )
        cids = [str(c) for c in (rec.get("cookie_ids") or []) if c]
        aids = [str(a) for a in (rec.get("account_ids") or []) if a]
        matched_accounts = []
        for acc in all_accounts:
            if acc.id in aids or (acc.cookie_id and acc.cookie_id in cids):
                matched_accounts.append(
                    {
                        "id": acc.id,
                        "name": acc.name,
                        "email": acc.email,
                        "auth_user": acc.auth_user,
                        "tier": acc.tier,
                        "enabled": acc.enabled,
                        "cookie_id": acc.cookie_id,
                    }
                )
                if acc.cookie_id:
                    cookie_id_to_browser.setdefault(acc.cookie_id, label)
        for cid in cids:
            cookie_id_to_browser.setdefault(cid, label)

        live = connected_map.get(iid)
        instances_view.append(
            {
                "instance_id": iid,
                "browser_hint": rec.get("browser_hint") or (mapped_prof or {}).get("browser") or "edge",
                "browser_label": label,
                "connected": live is not None,
                "extension_version": (live or {}).get("extension_version"),
                "last_sync_at": rec.get("last_sync_at"),
                "cookie_ids": cids,
                "accounts": matched_accounts,
            }
        )

    # 补充刚连上但尚未推送过账号的新在线实例
    for iid, live in connected_map.items():
        if any(x["instance_id"] == iid for x in instances_view):
            continue
        mapped_prof = iid_to_profile.get(iid)
        label = (
            str(mapped_prof["display_name"])
            if mapped_prof is not None
            else str(live.get("browser_label") or "浏览器")
        )
        instances_view.append(
            {
                "instance_id": iid,
                "browser_hint": live.get("browser_hint") or (mapped_prof or {}).get("browser") or "edge",
                "browser_label": label,
                "connected": True,
                "extension_version": live.get("extension_version"),
                "last_sync_at": None,
                "cookie_ids": [],
                "accounts": [],
            }
        )

    # 给发现的本机配置文件精确关联对应的扩展实例与账号数
    for prof in profiles:
        b_type = prof["browser"]
        prof_iids = set(prof.get("instance_ids") or [])
        matching_insts = [
            inst for inst in instances_view if inst["instance_id"] in prof_iids
        ]
        if not matching_insts:
            matching_insts = [
                inst
                for inst in instances_view
                if inst["browser_hint"] == b_type
                and (
                    inst["browser_label"] == prof["display_name"]
                    or prof["profile_dir"] in str(inst["browser_label"])
                    or (
                        not prof_iids
                        and len([p for p in profiles if p["browser"] == b_type]) == 1
                    )
                )
            ]
        prof_accounts = []
        seen_aid: set[str] = set()
        for inst in matching_insts:
            for acc in inst["accounts"]:
                if acc["id"] not in seen_aid and acc["id"] in acc_by_id:
                    seen_aid.add(acc["id"])
                    prof_accounts.append(acc)
        prof["connected"] = any(inst["connected"] for inst in matching_insts)
        prof["instance_id"] = (
            next((inst["instance_id"] for inst in matching_insts if inst["connected"]), None)
            or (matching_insts[0]["instance_id"] if matching_insts else None)
            or (prof["instance_ids"][-1] if prof.get("instance_ids") else None)
        )
        prof["accounts"] = prof_accounts
        prof["account_count"] = len(prof_accounts)

    return {
        "profiles": profiles,
        "instances": instances_view,
        "cookie_id_to_browser": cookie_id_to_browser,
        "connected_count": len(connected_map),
    }


def update_browser_profile_setting(
    profile_key: str,
    *,
    auto_launch: bool | None = None,
    display_name: str | None = None,
) -> dict[str, Any]:
    """在 Web 前台开启/关闭某个已装扩展浏览器的自动启动，或修改其别名。"""
    prefs = load_launcher_prefs()
    disabled = {str(x) for x in (prefs.get("disabled_profiles") or []) if x}
    aliases = dict(prefs.get("profile_aliases") or {})

    if auto_launch is True:
        disabled.discard(profile_key)
    elif auto_launch is False:
        disabled.add(profile_key)

    if display_name is not None:
        clean = display_name.strip()
        if clean:
            aliases[profile_key] = clean
        else:
            aliases.pop(profile_key, None)

    saved = save_launcher_prefs(
        {
            "disabled_profiles": sorted(disabled),
            "profile_aliases": aliases,
        }
    )
    return {
        "ok": True,
        "profile_key": profile_key,
        "disabled_profiles": saved.get("disabled_profiles", []),
        "profile_aliases": saved.get("profile_aliases", {}),
    }


def open_pg_in_real_browser(
    url: str = PG_URL,
    *,
    preferred_browser: str | None = None,
    profile_dir: str | None = None,
) -> dict[str, Any]:
    """在用户自己的真实 Chrome/Edge（指定配置）中打开 Google PG 页面。"""
    exe = find_real_browser_executable(preferred_browser)
    try:
        if exe:
            args = [exe]
            if profile_dir:
                args.append(f"--profile-directory={profile_dir}")
            args.append(url)
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {"ok": True, "browser_exe": exe, "profile_dir": profile_dir, "url": url}
        if hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
            return {"ok": True, "browser_exe": "system-default", "url": url}
        return {"ok": False, "error": "当前系统未找到 Chrome/Edge 可执行文件"}
    except Exception as exc:
        return {"ok": False, "error": f"打开真实浏览器失败: {exc}"}


def launch_enabled_extension_browsers(url: str = PG_URL) -> dict[str, Any]:
    """启动全部已安装扩展且未在 Web 前台禁用的浏览器配置文件并打开 PG。"""
    profiles = discover_extension_profiles()
    launched: list[dict[str, Any]] = []
    skipped: list[str] = []
    for prof in profiles:
        if not prof.get("auto_launch", True):
            skipped.append(str(prof["profile_key"]))
            continue
        res = open_pg_in_real_browser(
            url,
            preferred_browser=str(prof["browser"]),
            profile_dir=str(prof["profile_dir"]),
        )
        launched.append({"profile_key": prof["profile_key"], **res})
    return {
        "ok": True,
        "launched": launched,
        "skipped": skipped,
        "total_profiles": len(profiles),
    }


__all__ = [
    "EXTENSION_ID",
    "PG_URL",
    "discover_extension_profiles",
    "find_real_browser_executable",
    "get_browsers_overview",
    "get_connected_instances",
    "get_status",
    "import_all_from_extension",
    "is_connected",
    "launch_enabled_extension_browsers",
    "load_launcher_prefs",
    "mark_extension_seen",
    "notify_config_changed",
    "open_pg_in_real_browser",
    "report_from_extension",
    "request_refresh",
    "save_launcher_prefs",
    "sync_pool_cookies_only",
    "update_browser_profile_setting",
    "wait_for_command",
]
