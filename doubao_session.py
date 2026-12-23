"""doubao2api — extract a Doubao web session from the desktop client.

The Doubao desktop app is a Chromium shell that keeps its login in
``%LOCALAPPDATA%\\Doubao\\User Data\\Default\\Network\\Cookies``. Chrome holds an
exclusive lock on that file while the app runs, so we read it through a VSS
shadow copy with raw Win32 calls (Git Bash and PowerShell both mangle the
``\\\\?\\GLOBALROOT`` prefix).

Cookies are Chromium v10/v11/v20 (AES-256-GCM, key sealed with DPAPI under the
current user). Records may carry a 32-byte SHA256(host_key) prefix, which we
strip.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import unquote

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Chromium timestamps count microseconds since 1601-01-01 UTC.
_CHROME_EPOCH_OFFSET_US = 11644473600 * 1_000_000
# Reasonable Unix expiry range: 2000-01-01 .. 2100-01-01 UTC.
_MIN_UNIX_EXPIRES = 946684800
_MAX_UNIX_EXPIRES = 4102444800

_VALID_COOKIE_PREFIXES = (b"v10", b"v11", b"v20")
_AUTH_COOKIE_NAMES = ("sessionid", "sessionid_ss", "sid_tt")
_EXPIRING_SOON_SECONDS = 86400.0
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_logger = logging.getLogger("doubao2api.session")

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


def _log_error(message: str) -> None:
    _logger.error(message)
    mod = sys.modules.get("telemetry")
    hub = getattr(mod, "logs", None) if mod is not None else None
    if hub is not None:
        try:
            hub.error("session", message)
        except Exception:
            pass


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
    if not isinstance(enc, (bytes, bytearray, memoryview)):
        raise ValueError("encrypted cookie must be bytes")
    enc_bytes = bytes(enc)
    if len(enc_bytes) <= 15:
        raise ValueError("encrypted cookie too short")
    prefix = enc_bytes[:3]
    if prefix not in _VALID_COOKIE_PREFIXES:
        raise ValueError("unsupported encrypted cookie prefix: %r" % prefix)
    raw = AESGCM(key).decrypt(enc_bytes[3:15], enc_bytes[15:], None)
    # Chromium >= 130 prefixes the plaintext with SHA256(host_key), including empty values.
    if len(raw) >= 32 and raw[:32] == hashlib.sha256(host.encode("utf-8")).digest():
        raw = raw[32:]
    return raw.decode("utf-8")


def _chrome_us_to_unix(expires_utc: Any) -> int | None:
    """Convert Chrome WebKit microseconds since 1601-01-01 into bounded Unix seconds."""
    if expires_utc is None or isinstance(expires_utc, bool):
        return None
    try:
        raw_us = int(expires_utc)
    except (TypeError, ValueError):
        return None
    if raw_us <= 0:
        return None
    unix_s = (raw_us - _CHROME_EPOCH_OFFSET_US) // 1_000_000
    if unix_s < _MIN_UNIX_EXPIRES:
        return None
    if unix_s > _MAX_UNIX_EXPIRES:
        return _MAX_UNIX_EXPIRES
    return int(unix_s)


def _normalize_unix_expires(value: Any) -> int | None:
    """Normalize an imported expiry value (Unix s / Unix ms / Chrome us) into Unix seconds."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    # Distinguish Chrome WebKit microseconds (>1e15) and Unix milliseconds (>1e12).
    if num > 1e15:
        return _chrome_us_to_unix(int(num))
    if num > 1e12:
        num = num / 1000.0
    unix_s = int(num)
    if unix_s < _MIN_UNIX_EXPIRES:
        return None
    if unix_s > _MAX_UNIX_EXPIRES:
        return _MAX_UNIX_EXPIRES
    return unix_s


def _extract_import_expires(item: dict[str, Any]) -> int | None:
    for key in ("expires", "expirationDate", "expiry", "expiresAt"):
        if key in item and item[key] is not None:
            ts = _normalize_unix_expires(item[key])
            if ts is not None:
                return ts
    if "expires_utc" in item and item["expires_utc"] is not None:
        return _chrome_us_to_unix(item["expires_utc"])
    return None


def _copy_sqlite_bundle(base_src: str, dest_dir: str) -> str:
    """Copy main SQLite file plus optional -wal sidecar (never -shm) via shared Win32 reads."""
    db_dest = os.path.join(dest_dir, "Cookies")
    with open(db_dest, "wb") as f:
        f.write(_read_file_shared(base_src))
    # Never copy -shm: copying a live shared-memory WAL index from another process
    # can corrupt SQLite page lookups; SQLite rebuilds -shm cleanly from -wal.
    try:
        wal = _read_file_shared(base_src + "-wal")
    except OSError:
        wal = None
    if wal is not None:
        with open(db_dest + "-wal", "wb") as f:
            f.write(wal)
    return db_dest


def _verify_cookies_db(db_path: str) -> None:
    """Run PRAGMA quick_check and probe the cookies table to catch live-copy corruption."""
    con = sqlite3.connect(db_path)
    try:
        row = con.execute("PRAGMA quick_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise sqlite3.DatabaseError("PRAGMA quick_check failed: %r" % (row,))
        con.execute("SELECT COUNT(*) FROM cookies").fetchone()
    finally:
        con.close()


def _clean_temp_db_files(temp_dir: str) -> None:
    for fname in ("Cookies", "Cookies-wal", "Cookies-shm"):
        fpath = os.path.join(temp_dir, fname)
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
            except OSError:
                pass


def _snapshot_cookies_file(profile: str = DEFAULT_PROFILE) -> tuple[str, str, str | None]:
    """Return (temp_dir, readable copy of the profile's cookie DB, shadow id we created)."""
    absolute = os.path.join(USER_DATA, profile, "Network", "Cookies")
    if not os.path.isfile(absolute):
        raise FileNotFoundError(absolute)
    drive = os.path.splitdrive(absolute)[0] or "C:"
    # Shadow device paths carry no drive letter: \Users\...\Cookies
    rel = absolute.split(":", 1)[1]
    temp_dir = tempfile.mkdtemp(prefix="doubao_cookies_")

    # Fast path: copy main DB + -wal and verify integrity; fall back to VSS on
    # lock error or SQLite DatabaseError (e.g. concurrent write tearing).
    try:
        db_out = _copy_sqlite_bundle(absolute, temp_dir)
        _verify_cookies_db(db_out)
        return temp_dir, db_out, None
    except (OSError, sqlite3.DatabaseError):
        _clean_temp_db_files(temp_dir)

    # Locked or inconsistent fast copy: snapshot the volume via VSS.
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
    """Create a client-accessible shadow copy via CIM; return (device path, shadow id)."""
    safe_volume = volume.replace("'", "")
    script = (
        "$ErrorActionPreference='Stop';"
        "$r=Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create "
        "-Arguments @{Volume='%s';Context='ClientAccessible'};"
        "if($r.ReturnValue -eq 0){"
        "$s=Get-CimInstance -ClassName Win32_ShadowCopy|Where-Object{$_.ID -eq $r.ShadowID};"
        "if($s){Write-Output ($s.ID + '|' + $s.DeviceObject)}}" % safe_volume
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=180,
            encoding="utf-8", errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        return None, None
    for line in reversed((res.stdout or "").strip().splitlines()):
        if "|" in line:
            sid, _, dev = line.strip().partition("|")
            return (dev.strip() or None), (sid.strip() or None)
    return None, None


def _delete_shadow_copy(shadow_id: str | None) -> None:
    """Delete only the shadow copy this module created via CIM.

    The old code deleted *every* Win32_ShadowCopy on the machine, which also
    wiped System Restore points and other backup tools' snapshots.
    """
    if not shadow_id or not all(c in "0123456789abcdefABCDEF{}-" for c in shadow_id):
        return
    script = (
        "$ErrorActionPreference='Stop';"
        "$s=Get-CimInstance -ClassName Win32_ShadowCopy|Where-Object{$_.ID -eq '%s'};"
        "if($s){$s|Remove-CimInstance}" % shadow_id
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=120,
            encoding="utf-8", errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            err_detail = (res.stderr or res.stdout or "").strip()[:300]
            _log_error(
                "删除 VSS 卷影副本失败 (ShadowID=%s, exit=%d): %s"
                % (shadow_id, res.returncode, err_detail or "未知错误")
            )
    except Exception as exc:
        _log_error("删除 VSS 卷影副本异常 (ShadowID=%s): %s" % (shadow_id, exc))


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
        expires = _chrome_us_to_unix(expires_utc)
        host_only = not str(host).startswith(".")
        # later duplicates win in _finish, mirroring browser cookie ordering
        records.append({
            "host": host,
            "name": name,
            "value": value,
            "path": path or "/",
            "secure": bool(secure),
            "httpOnly": bool(httponly),
            "host_only": host_only,
            "expires": expires,
        })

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
        elif isinstance(data, dict) and any(k in data for k in _AUTH_COOKIE_NAMES):
            data = [{"host": ".doubao.com", "name": str(k), "value": str(v)}
                    for k, v in data.items() if k and isinstance(v, (str, int, float))]
        if not isinstance(data, list):
            raise ValueError("JSON 里没有找到 Cookie 列表")
        for item in data:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            host = str(item.get("host") or item.get("domain") or ".doubao.com")
            if "doubao.com" not in host:
                continue
            if "host_only" in item and item["host_only"] is not None:
                host_only = bool(item["host_only"])
            elif "hostOnly" in item and item["hostOnly"] is not None:
                host_only = bool(item["hostOnly"])
            else:
                host_only = not host.startswith(".")
            expires = _extract_import_expires(item)
            records.append({
                "host": host,
                "name": str(item["name"]),
                "value": str(item.get("value", "")),
                "path": item.get("path") or "/",
                "secure": bool(item.get("secure", True)),
                "httpOnly": bool(item.get("httpOnly", False)),
                "host_only": host_only,
                "expires": expires,
            })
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
                records.append({
                    "host": ".doubao.com",
                    "name": name.strip(),
                    "value": value.strip(),
                    "path": "/",
                    "secure": True,
                    "httpOnly": False,
                    "host_only": False,
                    "expires": None,
                })
    if not records:
        raise ValueError("没有解析出 doubao.com 的 Cookie")
    names = {r["name"] for r in records}
    if not names & set(_AUTH_COOKIE_NAMES):
        raise ValueError("缺少 sessionid，这份 Cookie 看起来没有登录态")
    return _finish(records, source="import")


def _mask_secret(value: str) -> str:
    return value[:4] + "****" + value[-4:] if len(value) > 10 else "****"


def session_info(session: dict | None, path: str | None = None) -> dict:
    """Summarise a session for display without exposing secret values."""
    if not session:
        return {"present": False}
    cookies = session.get("cookies") or {}
    host_cookies = session.get("host_cookies") or []

    auth_name = ""
    auth_val = ""
    for cname in _AUTH_COOKIE_NAMES:
        cand = str(cookies.get(cname) or "").strip()
        if cand:
            auth_name = cname
            auth_val = cand
            break

    info: dict[str, Any] = {
        "present": True,
        "cookie_count": len(host_cookies),
        "source": session.get("source") or "desktop-client",
        "extracted_at": session.get("extracted_at"),
        "has_sessionid": bool(auth_val),
        "is_expired": False,
        "expiring_soon": False,
    }
    if not info["extracted_at"] and path and os.path.isfile(path):
        info["extracted_at"] = int(os.path.getmtime(path))
    if auth_val:
        info["sessionid_masked"] = _mask_secret(auth_val)
        info["sessionid_cookie"] = auth_name

    # sid_guard = "<sessionid>|<issued ts>|<max age>|<expires>" (URL-encoded)
    expires_at: float | None = None
    guard = unquote(str(cookies.get("sid_guard") or ""))
    parts = guard.split("|")
    if len(parts) >= 3:
        try:
            issued, max_age = int(parts[1]), int(parts[2])
            info["issued_at"] = issued
            expires_at = float(issued + max_age)
        except ValueError:
            pass

    # Fallback: use auth cookie's persisted expires metadata when sid_guard is absent.
    if expires_at is None and isinstance(host_cookies, list):
        auth_expiries: dict[str, int] = {}
        for rec in host_cookies:
            if not isinstance(rec, dict):
                continue
            rname = str(rec.get("name") or "")
            if rname not in _AUTH_COOKIE_NAMES:
                continue
            exp_ts = _normalize_unix_expires(rec.get("expires"))
            if exp_ts is not None:
                auth_expiries[rname] = exp_ts
        if auth_name and auth_name in auth_expiries:
            expires_at = float(auth_expiries[auth_name])
        elif auth_expiries:
            for cname in _AUTH_COOKIE_NAMES:
                if cname in auth_expiries:
                    expires_at = float(auth_expiries[cname])
                    break

    if expires_at is not None:
        now = time.time()
        remaining_s = expires_at - now
        info["expires_at"] = int(expires_at)
        info["days_left"] = round(remaining_s / 86400.0, 1)
        info["is_expired"] = remaining_s <= 0.0
        info["expiring_soon"] = (not info["is_expired"]) and (remaining_s < _EXPIRING_SOON_SECONDS)

    for name in ("uid_tt", "passport_auth_status"):
        if cookies.get(name):
            info.setdefault("uid_hint", str(cookies[name])[:6] + "…")
            break
    return info


def _main() -> int:
    out = sys.argv[1] if len(sys.argv) > 1 else "session.json"
    sess = extract_session()
    with open(out, "w", encoding="utf-8") as f:
        json.dump(sess, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    info = session_info(sess, path=out)
    print("cookies: %d" % info.get("cookie_count", len(sess.get("cookies") or {})))
    print("has_sessionid: %s" % info.get("has_sessionid", False))
    if info.get("sessionid_masked"):
        label = info.get("sessionid_cookie") or "sessionid"
        print("  %-14s %s" % (label, info["sessionid_masked"]))
    if info.get("uid_hint"):
        print("  %-14s %s" % ("uid_hint", info["uid_hint"]))
    if "days_left" in info:
        status = "EXPIRED" if info.get("is_expired") else ("EXPIRING_SOON" if info.get("expiring_soon") else "OK")
        print("  %-14s %.1f days (%s)" % ("expires_in", info["days_left"], status))
    print("written: %s" % os.path.abspath(out))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
