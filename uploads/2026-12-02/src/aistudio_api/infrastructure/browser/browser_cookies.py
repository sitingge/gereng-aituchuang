"""从本机浏览器 profile 直接读 Google Cookie（Chrome / Edge, Windows DPAPI）。"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("browser.cookies")

GOOGLE_COOKIE_NAMES = {
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
    "LSID",
    "__Host-1PLSID",
    "__Host-3PLSID",
}


def _profile_roots() -> list[Path]:
    local = os.environ.get("LOCALAPPDATA", "")
    roots: list[Path] = []
    if local:
        roots.append(Path(local) / "Google" / "Chrome" / "User Data")
        roots.append(Path(local) / "Microsoft" / "Edge" / "User Data")
    return [r for r in roots if r.is_dir()]


def list_browser_profiles() -> list[dict[str, object]]:
    """列出本机可用浏览器 profile（含 Cookies 数据库路径）。"""
    rows: list[dict[str, object]] = []
    for root in _profile_roots():
        browser = "chrome" if "Chrome" in root.parts else "edge"
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name != "Default" and not entry.name.startswith("Profile "):
                continue
            for rel in ("Network/Cookies", "Cookies"):
                candidate = entry / rel
                if candidate.is_file():
                    rows.append(
                        {
                            "browser": browser,
                            "profile": entry.name,
                            "path": str(candidate),
                            "size_kb": round(candidate.stat().st_size / 1024, 1),
                        }
                    )
                    break
    return rows


def _dpapi_unprotect(blob: bytes) -> bytes:
    """用 Windows DPAPI 解出 Chrome/Edge 的 AES 主密钥。"""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(blob, len(blob))
    blob_in = DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("DPAPI 解密失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _load_master_key(profile_root: Path) -> bytes | None:
    local_state = profile_root / "Local State"
    if not local_state.is_file():
        return None
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except Exception:
        return None
    encrypted_key = data.get("os_crypt", {}).get("encrypted_key")
    if not encrypted_key:
        return None
    raw = base64.b64decode(encrypted_key)
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    try:
        return _dpapi_unprotect(raw)
    except Exception as exc:
        logger.debug("读取浏览器主密钥失败: %s", exc)
        return None


def _decrypt_value(encrypted: bytes, master_key: bytes | None) -> str:
    """解密 Chrome v10/v11(AES-GCM) 或旧版 DPAPI 值。"""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception:
        AESGCM = None  # type: ignore[assignment]

    if encrypted[:3] in (b"v10", b"v11") and master_key and AESGCM is not None:
        nonce = encrypted[3:15]
        payload = encrypted[15:]
        try:
            return AESGCM(master_key).decrypt(nonce, payload, None).decode("utf-8")
        except Exception:
            return ""
    if not encrypted[:3].startswith(b"v"):
        try:
            return _dpapi_unprotect(encrypted).decode("utf-8")
        except Exception:
            return ""
    return ""


def _copy_shared(src: Path, dst: Path) -> bool:
    """按共享读方式复制文件（浏览器会独占 Cookies 数据库）。"""
    import ctypes
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    FILE_SHARE_ALL = 0x00000007
    OPEN_EXISTING = 3
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(str(src)),
        GENERIC_READ,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == wintypes.HANDLE(-1).value or handle is None:
        return False
    try:
        chunks = []
        buf = ctypes.create_string_buffer(1024 * 256)
        read = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read), None):
            if read.value == 0:
                break
            chunks.append(buf.raw[: read.value])
        dst.write_bytes(b"".join(chunks))
        return True
    finally:
        kernel32.CloseHandle(handle)


def read_google_cookies_from_profile(cookies_db: str | Path) -> dict[str, str]:
    """从浏览器 Cookies 数据库读取指定域名的 Google 登录 Cookie。

    直接读会被浏览器占用锁住，所以先复制到临时文件再读。
    """
    db_path = Path(cookies_db)
    if not db_path.is_file():
        return {}
    profile_root = db_path.parent.parent.parent
    master_key = _load_master_key(profile_root)
    tmpdir = tempfile.mkdtemp(prefix="cookies-")
    tmp_db = Path(tmpdir) / "Cookies"
    try:
        if not _copy_shared(db_path, tmp_db):
            logger.debug("共享读打开失败: %s", db_path)
            return {}
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.is_file():
                _copy_shared(sidecar, Path(str(tmp_db) + suffix))
        conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT host_key, name, encrypted_value, value FROM cookies "
                "WHERE host_key LIKE '%google.com'"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("读取浏览器 Cookie 数据库失败: %s", exc)
        return {}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    result: dict[str, str] = {}
    for host_key, name, encrypted_value, plain in rows:
        if name not in GOOGLE_COOKIE_NAMES:
            continue
        value = plain or _decrypt_value(bytes(encrypted_value or b""), master_key)
        if not value:
            continue
        # 域名越具体优先级越高（.google.com 会被 aistudio 覆盖）
        if name in result and not host_key.startswith("."):
            result[name] = value
        else:
            result.setdefault(name, value)
    return result


def pick_profile_with_login() -> tuple[dict[str, str], dict[str, object] | None]:
    """在所有浏览器 profile 里找一份带 SAPISID 的 Google 登录 Cookie。"""
    for profile in list_browser_profiles():
        cookies = read_google_cookies_from_profile(str(profile["path"]))
        if cookies.get("SAPISID") and cookies.get("SID"):
            logger.info(
                "从 %s/%s 读到 Google Cookie: %d 项",
                profile["browser"],
                profile["profile"],
                len(cookies),
            )
            return cookies, profile
    return {}, None


__all__ = [
    "GOOGLE_COOKIE_NAMES",
    "list_browser_profiles",
    "pick_profile_with_login",
    "read_google_cookies_from_profile",
]
