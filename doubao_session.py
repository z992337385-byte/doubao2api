"""doubao2api — extract a Doubao web session from the desktop client.

The Doubao desktop app is a Chromium shell that keeps its login in
``%LOCALAPPDATA%\\Doubao\\User Data\\Default\\Network\\Cookies``. Chrome holds an
exclusive lock on that file while the app runs, so we read it through a VSS
shadow copy with raw Win32 calls (Git Bash and PowerShell both mangle the
``\\\\?\\GLOBALROOT`` prefix).

Cookies are Chromium v20 (AES-256-GCM, key sealed with DPAPI under the current
user). Records may carry a 32-byte SHA256(host_key) prefix, which we strip.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Chromium timestamps count microseconds since 1601-01-01 UTC.
_CHROME_EPOCH_OFFSET_US = 11644473600 * 1_000_000

USER_DATA = os.path.expandvars(r"%LOCALAPPDATA%\Doubao\User Data")
DEFAULT_PROFILE = "Default"

GENERIC_READ = 0x80000000
FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80

_k32 = ctypes.windll.kernel32
_k32.CreateFileW.restype = wt.HANDLE
_k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
_k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
_k32.CloseHandle.argtypes = [wt.HANDLE]

_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _read_file_shared(path: str) -> bytes:
    """Read a file other processes hold open, sharing read/write/delete."""
    h = _k32.CreateFileW(path, GENERIC_READ, FILE_SHARE_ALL, None, OPEN_EXISTING,
                         FILE_ATTRIBUTE_NORMAL, None)
    if not h or h == _INVALID_HANDLE:
        raise OSError("CreateFileW(%s) err=%d" % (path, _k32.GetLastError()))
    try:
        buf = ctypes.create_string_buffer(1 << 20)
        got = wt.DWORD(0)
        parts = []
        while True:
            if not _k32.ReadFile(h, buf, len(buf), ctypes.byref(got), None):
                raise OSError("ReadFile err=%d" % _k32.GetLastError())
            if got.value == 0:
                break
            parts.append(buf.raw[: got.value])
        return b"".join(parts)
    finally:
        _k32.CloseHandle(h)


def _dpapi_unseal(data: bytes) -> bytes:
    blob_in = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)),
                                           ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptUnprotectData err=%d" % _k32.GetLastError())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _k32.LocalFree(blob_out.pbData)


def _local_state_key() -> bytes:
    with open(os.path.join(USER_DATA, "Local State"), encoding="utf-8") as f:
        state = json.load(f)
    sealed = base64.b64decode(state["os_crypt"]["encrypted_key"])
    if sealed[:5] != b"DPAPI":
        raise RuntimeError("unexpected key header: %r" % sealed[:5])
    return _dpapi_unseal(sealed[5:])


def _decrypt_cookie(key: bytes, host: str, enc: bytes) -> str:
    if not enc or len(enc) <= 15:
        raise ValueError("encrypted cookie too short")
    raw = AESGCM(key).decrypt(enc[3:15], enc[15:], None)
    # Chromium >= 130 prefixes the plaintext with SHA256(host_key)
    if len(raw) > 32 and raw[:32] == hashlib.sha256(host.encode()).digest():
        raw = raw[32:]
    return raw.decode("utf-8")


def _copy_sqlite_bundle(base_src: str, dest_dir: str) -> str:
    """Copy main SQLite file plus optional -wal and -shm sidecars via shared Win32 reads."""
    db_dest = os.path.join(dest_dir, "Cookies")
    with open(db_dest, "wb") as f:
        f.write(_read_file_shared(base_src))
    for suffix in ("-wal", "-shm"):
        try:
            sidecar = _read_file_shared(base_src + suffix)
        except OSError:
            continue
        with open(db_dest + suffix, "wb") as f:
            f.write(sidecar)
    return db_dest


def _snapshot_cookies_file(profile: str = DEFAULT_PROFILE) -> tuple[str, str, str | None]:
    """Return (temp_dir, readable copy of the profile's cookie DB, shadow id we created)."""
    absolute = os.path.join(USER_DATA, profile, "Network", "Cookies")
    if not os.path.isfile(absolute):
        raise FileNotFoundError(absolute)
    drive = os.path.splitdrive(absolute)[0] or "C:"
    # Shadow device paths carry no drive letter: \Users\...\Cookies
    rel = absolute.split(":", 1)[1]
    temp_dir = tempfile.mkdtemp(prefix="doubao_cookies_")

    # Fast path: the file is not locked (client closed).
    try:
        db_out = _copy_sqlite_bundle(absolute, temp_dir)
        return temp_dir, db_out, None
    except OSError:
        pass

    # Locked: snapshot the volume.
    shadow, shadow_id = _create_shadow_copy(drive + "\\")
    if not shadow:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise RuntimeError(
            "Cookie 数据库被豆包客户端锁住，且无法创建卷影副本。"
            "请用管理员权限运行，或先退出豆包客户端再试。")
    try:
        shadow_path = "%s\\%s" % (shadow, rel.lstrip("\\").replace("/", "\\"))
        db_out = _copy_sqlite_bundle(shadow_path, temp_dir)
        return temp_dir, db_out, shadow_id
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        _delete_shadow_copy(shadow_id)
        raise


def _create_shadow_copy(volume: str = "C:\\") -> tuple[str | None, str | None]:
    """Create a client-accessible shadow copy; return (device path, shadow id)."""
    script = (
        "$ErrorActionPreference='Stop';"
        "$c=[wmiclass]'root\\cimv2:Win32_ShadowCopy';"
        "$r=$c.Create('%s','ClientAccessible');"
        "if($r.ReturnValue -eq 0){"
        "$s=Get-WmiObject Win32_ShadowCopy|Where-Object{$_.ID -eq $r.ShadowID};"
        "Write-Output ($s.ID + '|' + $s.DeviceObject)}" % volume.replace("'", "")
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=180,
            encoding="utf-8", errors="replace")
    except Exception:
        return None, None
    for line in reversed((res.stdout or "").strip().splitlines()):
        if "|" in line:
            sid, _, dev = line.strip().partition("|")
            return (dev.strip() or None), (sid.strip() or None)
    return None, None


def _delete_shadow_copy(shadow_id: str | None) -> None:
    """Delete only the shadow copy this module created.

    The old code deleted *every* Win32_ShadowCopy on the machine, which also
    wiped System Restore points and other backup tools' snapshots.
    """
    if not shadow_id or not all(c in "0123456789abcdefABCDEF{}-" for c in shadow_id):
        return
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-WmiObject Win32_ShadowCopy | Where-Object { $_.ID -eq '%s' } "
                    "| ForEach-Object { $_.Delete() }" % shadow_id],
                   capture_output=True, timeout=120)


def extract_session(profile: str = DEFAULT_PROFILE, prune_shadows: bool = True) -> dict:
    """Return {'cookies': {...}, 'host_cookies': [...], 'cookie_header': str}."""
    key = _local_state_key()
    temp_dir, db, shadow_id = _snapshot_cookies_file(profile)
    try:
        con = sqlite3.connect(db)
        try:
            rows = con.execute(
                "select host_key,name,encrypted_value,value,path,is_secure,is_httponly,"
                "expires_utc,creation_utc from cookies order by creation_utc asc"
            ).fetchall()
        finally:
            con.close()
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        if prune_shadows:
            _delete_shadow_copy(shadow_id)

    now_chrome_us = int(time.time() * 1_000_000) + _CHROME_EPOCH_OFFSET_US
    records = []
    decrypt_failed = 0
    failed_prefixes: set[str] = set()
    for host, name, enc, plain, path, secure, httponly, expires_utc, _created in rows:
        if not host.endswith("doubao.com"):
            continue
        if expires_utc and int(expires_utc) > 0 and int(expires_utc) < now_chrome_us:
            continue
        if plain:
            value = plain
        else:
            try:
                value = _decrypt_cookie(key, host, enc)
            except Exception:
                decrypt_failed += 1
                if isinstance(enc, (bytes, bytearray)) and len(enc) >= 3:
                    failed_prefixes.add(bytes(enc[:3]).decode("ascii", errors="replace"))
                continue
        # later duplicates win in _finish, mirroring browser cookie ordering
        records.append({"host": host, "name": name, "value": value,
                        "path": path or "/", "secure": bool(secure),
                        "httpOnly": bool(httponly)})

    if not records and decrypt_failed > 0:
        prefixes = ", ".join(sorted(failed_prefixes)) or "unknown"
        raise RuntimeError(
            "找到 %d 条 doubao.com Cookie 但全部解密失败（加密前缀: %s）。"
            "豆包桌面客户端可能已启用新版 App-Bound 加密，请改用控制台“手动粘贴 Cookie / JSON”导入。"
            % (decrypt_failed, prefixes)
        )

    return _finish(records, source="desktop-client")


def _finish(records: list[dict], source: str) -> dict:
    cookies: dict[str, str] = {}
    for rec in records:
        cookies[rec["name"]] = rec["value"]
    header = "; ".join("%s=%s" % (k, v) for k, v in cookies.items())
    return {"cookies": cookies, "host_cookies": records, "cookie_header": header,
            "source": source, "extracted_at": int(time.time())}


def parse_import(text: str) -> dict:
    """Build a session from pasted cookies.

    Accepts a ``Cookie:`` header string (``a=b; c=d``), a JSON array exported by
    a browser cookie extension, or a previously saved session.json.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("内容为空")
    records: list[dict] = []
    if raw[:1] in "[{":
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("JSON 格式不正确: %s" % exc) from exc
        if isinstance(data, dict) and data.get("host_cookies"):
            data = data["host_cookies"]
        elif isinstance(data, dict) and isinstance(data.get("cookies"), list):
            data = data["cookies"]
        elif isinstance(data, dict) and isinstance(data.get("cookies"), dict):
            data = [{"host": ".doubao.com", "name": str(k), "value": str(v)}
                    for k, v in data["cookies"].items() if k]
        elif isinstance(data, dict) and any(k in data for k in ("sessionid", "sessionid_ss", "sid_tt")):
            data = [{"host": ".doubao.com", "name": str(k), "value": str(v)}
                    for k, v in data.items() if k and isinstance(v, (str, int, float))]
        if not isinstance(data, list):
            raise ValueError("JSON 里没有找到 Cookie 列表")
        for item in data:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            host = item.get("host") or item.get("domain") or ".doubao.com"
            if "doubao.com" not in host:
                continue
            records.append({"host": host, "name": str(item["name"]),
                            "value": str(item.get("value", "")),
                            "path": item.get("path") or "/",
                            "secure": bool(item.get("secure", True)),
                            "httpOnly": bool(item.get("httpOnly", False))})
    else:
        # Handle multi-line copied request headers (e.g. from DevTools) cleanly.
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        cookie_line = next((ln for ln in lines if ln.lower().startswith("cookie:")), None)
        if cookie_line is not None:
            raw = cookie_line[7:]
        elif raw.lower().startswith("cookie:"):
            raw = raw[7:]
        else:
            raw = "; ".join(lines)
        for part in raw.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name:
                records.append({"host": ".doubao.com", "name": name.strip(),
                                "value": value.strip(), "path": "/",
                                "secure": True, "httpOnly": False})
    if not records:
        raise ValueError("没有解析出 doubao.com 的 Cookie")
    names = {r["name"] for r in records}
    if not names & {"sessionid", "sessionid_ss", "sid_tt"}:
        raise ValueError("缺少 sessionid，这份 Cookie 看起来没有登录态")
    return _finish(records, source="import")


def session_info(session: dict | None, path: str | None = None) -> dict:
    """Summarise a session for display without exposing secret values."""
    if not session:
        return {"present": False}
    cookies = session.get("cookies") or {}
    info: dict = {"present": True, "cookie_count": len(session.get("host_cookies") or []),
                  "source": session.get("source") or "desktop-client",
                  "extracted_at": session.get("extracted_at"),
                  "has_sessionid": bool(cookies.get("sessionid"))}
    if not info["extracted_at"] and path and os.path.isfile(path):
        info["extracted_at"] = int(os.path.getmtime(path))
    sid = cookies.get("sessionid") or ""
    if sid:
        info["sessionid_masked"] = sid[:4] + "****" + sid[-4:] if len(sid) > 10 else "****"
    # sid_guard = "<sessionid>|<issued ts>|<max age>|<expires>" (URL-encoded)
    guard = unquote(cookies.get("sid_guard") or "")
    parts = guard.split("|")
    if len(parts) >= 3:
        try:
            issued, max_age = int(parts[1]), int(parts[2])
            info["issued_at"] = issued
            info["expires_at"] = issued + max_age
            info["days_left"] = round((issued + max_age - time.time()) / 86400, 1)
        except ValueError:
            pass
    for name in ("uid_tt", "passport_auth_status"):
        if cookies.get(name):
            info.setdefault("uid_hint", cookies[name][:6] + "…")
            break
    return info


def _main() -> int:
    out = sys.argv[1] if len(sys.argv) > 1 else "session.json"
    sess = extract_session()
    with open(out, "w", encoding="utf-8") as f:
        json.dump(sess, f, ensure_ascii=False, indent=1)
    print("cookies: %d" % len(sess["cookies"]))
    for name in ("sessionid", "sid_guard", "ttwid", "multi_sids"):
        if name in sess["cookies"]:
            print("  %-12s %s" % (name, sess["cookies"][name][:50]))
    print("written: %s" % os.path.abspath(out))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
