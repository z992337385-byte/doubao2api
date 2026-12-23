"""doubao2api — paths, version and the persisted service configuration.

Everything the admin UI can change lives in ``config.json`` next to this file.
Unknown keys are ignored and missing keys fall back to DEFAULTS, so an old or
hand-edited file never stops the service from starting.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
import time
from typing import Any, Callable

VERSION = "0.2.1"
GITHUB_REPO = "z992337385-byte/doubao2api"

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
SESSION_PATH = os.path.join(HERE, "session.json")
DATA_DIR = os.path.join(HERE, "data")
LOG_DIR = os.path.join(HERE, "logs")
STATIC_DIR = os.path.join(HERE, "static")
# Persistent Camoufox profile: keeps device identity (device_id / fp / cookies /
# localStorage) across restarts, which is what upstream risk control looks at.
BROWSER_PROFILE_DIR = os.path.join(DATA_DIR, "browser_profile")

DEFAULTS: dict[str, Any] = {
    # listening address; changing these needs a full app restart
    "host": "127.0.0.1",
    "port": 2077,
    # browser
    "pages": 2,                 # concurrent tabs = max parallel requests
    "headless": True,
    # "auto": in-page fetch (honours model/ratio), falls back to UI typing
    # "fetch": in-page fetch only; "ui": always type into the composer
    "transport": "auto",
    "auto_restart": True,       # relaunch the browser if it crashes
    "reuse_conversation": False,
    "reuse_max_turns": 20,      # 0 = never auto-rotate until browser restart
    # requests
    "image_timeout": 240,
    "chat_timeout": 240,
    "default_image_model": "seedream-5.5",
    "default_reasoning_effort": "low",
    "force_image_ratio": "",    # empty = follow caller size; e.g. "3:4" to override
    "api_key": "",              # empty = no auth on /v1/*
    "admin_password": "",       # optional auth for /api/admin/* (recommended on 0.0.0.0)
    "cooldown_seconds": 120,    # pause after Doubao risk control fires
    "free_quota_exhausted_action": "fail_fast",  # fail_fast | fallback_work | try_anyway
    "retry_transient_errors": True,              # auto-retry once on transient upstream glitches
    "keepalive_whitespace": False,               # send leading spaces on slow non-stream responses
    "inject_single_image_guard": True,           # append single-image / ratio guard to prompts
    "disabled_models": [],
    "work_credit_per_image": 12.71,
    "cors_allow_origins": [],   # optional explicit CORS allowlist for /v1/*
}

ALLOWED_FREE_QUOTA_ACTIONS = {"fail_fast", "fallback_work", "try_anyway"}

ALLOWED_RATIOS = {
    "", "auto", "1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "9:21", "21:9",
}

ALLOWED_DEFAULT_IMAGE_MODELS = {
    "seedream-5.5",
    "seedream-5.0-pro",
    "seedream-5.0-flash",
    "seedream-4.5",
    "seedream-4.0",
    "work",
}

ALLOWED_TRANSPORTS = ("auto", "fetch", "ui")
ALLOWED_REASONING_EFFORTS = ("low", "medium", "high", "extra_high", "max")

# Keys that only take effect after the browser restarts.
RESTART_WORKER_KEYS = {"pages", "headless"}
# Keys that only take effect after the whole app restarts.
RESTART_APP_KEYS = {"host", "port"}

_logger = logging.getLogger("doubao2api.config")

# Write serialization lock (read-merge-validate-write) separated from cache refresh
# so lock-free load() is never stalled by Windows _atomic_replace() retry sleeps.
_write_lock = threading.Lock()
_cache_lock = threading.Lock()
_lock = _write_lock  # backwards-compatible alias

_cache: dict[str, Any] | None = None
_cache_stamp: tuple[int, int] | None = None
# Immutable snapshot tuple: (frozen_cfg, stamp, config_path)
_snapshot: tuple[dict[str, Any], tuple[int, int] | None, str] | None = None
_corrupt_on_load: bool = False


def _log_error(message: str) -> None:
    _logger.error(message)
    mod = sys.modules.get("telemetry")
    hub = getattr(mod, "logs", None) if mod is not None else None
    if hub is not None:
        try:
            hub.error("config", message)
        except Exception:
            pass


def _log_warn(message: str) -> None:
    _logger.warning(message)
    mod = sys.modules.get("telemetry")
    hub = getattr(mod, "logs", None) if mod is not None else None
    if hub is not None:
        try:
            hub.warn("config", message)
        except Exception:
            pass


def _copy_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with independent list instances so _cache stays immutable."""
    out = dict(cfg)
    for key, default in DEFAULTS.items():
        if isinstance(default, list) and key in out:
            out[key] = list(out[key])
    return out


def _atomic_replace(src: str, dst: str, retries: int = 5) -> None:
    """Replace dst with src, retrying brief Windows sharing violations."""
    last_exc: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.03 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _config_stat() -> tuple[int, int] | None:
    """Lightweight (mtime_ns, size) stat of config.json to avoid per-call disk reads."""
    try:
        st = os.stat(CONFIG_PATH)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _backup_corrupt_bytes(path: str, raw_bytes: bytes) -> str | None:
    """Write a durable .corrupt.<ts> backup next to path without overwriting existing backups."""
    ts = int(time.time())
    for suffix in range(100):
        cand = "%s.corrupt.%d" % (path, ts) if suffix == 0 else "%s.corrupt.%d.%d" % (path, ts, suffix)
        if not os.path.exists(cand):
            try:
                parent = os.path.dirname(cand)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(cand, "wb") as f:
                    f.write(raw_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                return cand
            except OSError as exc:
                _log_error("备份损坏配置文件失败 (%s): %s" % (cand, exc))
                return None
    return None


def _is_valid_host(host: Any) -> bool:
    if not isinstance(host, str) or not host:
        return False
    for ch in host:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "/\\?#":
            return False
    return True


def _normalize_cors_origins(raw_origins: Any, *, strict: bool) -> list[str]:
    if raw_origins is None:
        return []
    if not isinstance(raw_origins, (list, tuple, set)):
        if strict:
            raise ValueError("cors_allow_origins 必须是字符串列表")
        return []
    origins: list[str] = []
    seen: set[str] = set()
    for item in raw_origins:
        if item is None:
            continue
        s = str(item).strip()
        if not s:
            continue
        has_bad = any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s)
        valid_scheme = (s == "*") or s.startswith("http://") or s.startswith("https://")
        if has_bad or not valid_scheme:
            if strict:
                raise ValueError("cors_allow_origins 项无效（仅支持 '*' 或 http(s)://... 且不含空白/控制字符）: %r" % s)
            continue
        norm = "*" if s == "*" else s.rstrip("/")
        if norm not in seen:
            seen.add(norm)
            origins.append(norm)
    return origins


def _coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off", ""):
                return False
            raise ValueError("invalid bool: %r" % (value,))
        return bool(value)
    if isinstance(default, int):
        if isinstance(value, bool):
            raise ValueError("bool is not a valid int")
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("non-finite float for int field")
        return int(value)
    if isinstance(default, float):
        if isinstance(value, bool):
            raise ValueError("bool is not a valid float")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError("non-finite float value")
        return fval
    if isinstance(default, list):
        if value is None:
            return []
        if not isinstance(value, (list, tuple, set)):
            raise ValueError("expected list for %s" % key)
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    return "" if value is None else str(value)


def _clamp_int(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def _sanitize_loaded(cfg: dict[str, Any]) -> dict[str, Any]:
    """Defensively clamp/normalize values loaded from a hand-edited config.json."""
    if not _is_valid_host(cfg.get("host")):
        cfg["host"] = DEFAULTS["host"]
    cfg["port"] = _clamp_int(cfg["port"], 1, 65535)
    cfg["pages"] = _clamp_int(cfg["pages"], 1, 6)
    if cfg["transport"] not in ALLOWED_TRANSPORTS:
        cfg["transport"] = DEFAULTS["transport"]
    cfg["reuse_max_turns"] = _clamp_int(cfg["reuse_max_turns"], 0, 200)
    cfg["image_timeout"] = _clamp_int(cfg["image_timeout"], 30, 900)
    cfg["chat_timeout"] = _clamp_int(cfg["chat_timeout"], 30, 900)
    cfg["cooldown_seconds"] = _clamp_int(cfg["cooldown_seconds"], 0, 3600)
    if cfg["default_reasoning_effort"] not in ALLOWED_REASONING_EFFORTS:
        cfg["default_reasoning_effort"] = DEFAULTS["default_reasoning_effort"]
    cfg["force_image_ratio"] = str(cfg.get("force_image_ratio") or "").strip()
    if cfg["force_image_ratio"] not in ALLOWED_RATIOS:
        cfg["force_image_ratio"] = DEFAULTS["force_image_ratio"]
    if cfg["free_quota_exhausted_action"] not in ALLOWED_FREE_QUOTA_ACTIONS:
        cfg["free_quota_exhausted_action"] = DEFAULTS["free_quota_exhausted_action"]

    default_img = str(cfg.get("default_image_model") or "").strip()
    if default_img not in ALLOWED_DEFAULT_IMAGE_MODELS:
        default_img = DEFAULTS["default_image_model"]
    cfg["default_image_model"] = default_img

    # Keep disabled_models consistent with default_image_model on external load.
    disabled = [m for m in (cfg.get("disabled_models") or []) if m != default_img]
    cfg["disabled_models"] = disabled

    wci = cfg.get("work_credit_per_image")
    if isinstance(wci, bool) or not isinstance(wci, (int, float)) or not math.isfinite(wci):
        cfg["work_credit_per_image"] = DEFAULTS["work_credit_per_image"]
    else:
        cfg["work_credit_per_image"] = max(0.0, float(wci))

    cfg["cors_allow_origins"] = _normalize_cors_origins(cfg.get("cors_allow_origins"), strict=False)
    return cfg


def _publish_cache(cfg: dict[str, Any], stamp: tuple[int, int] | None, path: str) -> dict[str, Any]:
    global _cache, _cache_stamp, _snapshot
    frozen = _copy_cfg(cfg)
    _cache = frozen
    _cache_stamp = stamp
    _snapshot = (frozen, stamp, path)
    return _copy_cfg(frozen)


def is_corrupt_on_load() -> bool:
    """True when cold-start config.json was corrupt and backed up without overwriting."""
    return _corrupt_on_load


def load() -> dict[str, Any]:
    """Return a copy of the active config.

    Lock-free fast path when config.json's (mtime_ns, size) matches the cached
    immutable snapshot, so asyncio middleware never blocks behind _write_lock.
    """
    global _corrupt_on_load
    cfg_path = CONFIG_PATH
    snap = _snapshot
    if snap is not None and snap[0] is _cache and snap[1] == _cache_stamp and snap[2] == cfg_path:
        cached_cfg, cached_stamp, _ = snap
        stamp = _config_stat()
        if stamp is None:
            # File missing or atomic replace in flight: serve last valid snapshot.
            return _copy_cfg(cached_cfg)
        if stamp == cached_stamp:
            return _copy_cfg(cached_cfg)

    with _cache_lock:
        cfg_path = CONFIG_PATH
        snap = _snapshot
        has_valid_prev = (
            snap is not None
            and snap[0] is _cache
            and snap[1] == _cache_stamp
            and snap[2] == cfg_path
        )
        prev_cfg = snap[0] if has_valid_prev else None
        prev_stamp = snap[1] if has_valid_prev else None

        stamp = _config_stat()
        if stamp is None:
            if prev_cfg is not None:
                return _copy_cfg(prev_cfg)
            _corrupt_on_load = False
            return _publish_cache(DEFAULTS, None, cfg_path)
        if prev_cfg is not None and stamp == prev_stamp:
            return _copy_cfg(prev_cfg)

        try:
            with open(cfg_path, "rb") as f:
                data = f.read()
                st = os.fstat(f.fileno())
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            if prev_cfg is not None:
                return _copy_cfg(prev_cfg)
            return _publish_cache(DEFAULTS, None, cfg_path)

        try:
            raw = json.loads(data.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config root must be a JSON object")
        except (UnicodeDecodeError, ValueError) as exc:
            if prev_cfg is not None:
                # Fail-closed at runtime: retain the last known-good config in memory
                # instead of silently resetting security settings back to DEFAULTS.
                _log_error(
                    "读取 %s 失败（JSON 语法/结构错误: %s），已保留上次有效配置缓存（Fail-Closed）"
                    % (cfg_path, exc)
                )
                return _publish_cache(prev_cfg, stamp, cfg_path)

            # Cold-start corruption: preserve the user's original file on disk,
            # save a .corrupt.<ts> backup, mark _corrupt_on_load, and never silently
            # overwrite config.json with DEFAULTS.
            backup = _backup_corrupt_bytes(cfg_path, data)
            _corrupt_on_load = True
            _log_error(
                "冷启动加载 %s 失败（JSON 语法/结构错误: %s），已备份至 %s 并标记损坏状态；"
                "不会自动覆盖原文件，修复文件或显式保存/重置配置后恢复"
                % (cfg_path, exc, backup or "<备份失败>")
            )
            return _publish_cache(DEFAULTS, stamp, cfg_path)

        cfg = _copy_cfg(DEFAULTS)
        for key, value in raw.items():
            if key in DEFAULTS:
                try:
                    cfg[key] = _coerce(key, value)
                except (TypeError, ValueError, OverflowError):
                    pass
        _sanitize_loaded(cfg)
        _corrupt_on_load = False
        return _publish_cache(cfg, stamp, cfg_path)


def get(key: str) -> Any:
    return load()[key]


def validate(cfg: dict[str, Any]) -> None:
    if not _is_valid_host(cfg.get("host")):
        raise ValueError("监听地址 host 不能为空且不能包含空白、换行或非法字符")
    port = cfg.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("端口必须在 1-65535 之间")
    pages = cfg.get("pages")
    if isinstance(pages, bool) or not isinstance(pages, int) or not 1 <= pages <= 6:
        raise ValueError("标签页数量必须在 1-6 之间")
    if cfg.get("transport") not in ALLOWED_TRANSPORTS:
        raise ValueError("发送方式只能是 auto / fetch / ui")
    if cfg.get("default_reasoning_effort") not in ALLOWED_REASONING_EFFORTS:
        raise ValueError("推理强度只能是 low / medium / high / extra_high / max")
    cfg["force_image_ratio"] = str(cfg.get("force_image_ratio") or "").strip()
    if cfg["force_image_ratio"] not in ALLOWED_RATIOS:
        raise ValueError("强制画面比例无效")
    rmt = cfg.get("reuse_max_turns")
    if isinstance(rmt, bool) or not isinstance(rmt, int) or not 0 <= rmt <= 200:
        raise ValueError("单对话轮换次数必须在 0-200 之间")
    for key in ("image_timeout", "chat_timeout"):
        tv = cfg.get(key)
        if isinstance(tv, bool) or not isinstance(tv, int) or not 30 <= tv <= 900:
            raise ValueError("超时必须在 30-900 秒之间")
    cd = cfg.get("cooldown_seconds")
    if isinstance(cd, bool) or not isinstance(cd, int) or not 0 <= cd <= 3600:
        raise ValueError("冷却时间必须在 0-3600 秒之间")
    if cfg.get("free_quota_exhausted_action") not in ALLOWED_FREE_QUOTA_ACTIONS:
        raise ValueError("免费额度用尽策略只能是 fail_fast / fallback_work / try_anyway")

    default_img = str(cfg.get("default_image_model") or "").strip()
    if default_img not in ALLOWED_DEFAULT_IMAGE_MODELS:
        raise ValueError(
            "默认生图模型 %r 无效；可选: %s"
            % (default_img, ", ".join(sorted(ALLOWED_DEFAULT_IMAGE_MODELS)))
        )
    cfg["default_image_model"] = default_img

    raw_disabled = cfg.get("disabled_models")
    if raw_disabled is None:
        disabled: list[str] = []
    elif isinstance(raw_disabled, list):
        disabled = [str(m).strip() for m in raw_disabled if m is not None and str(m).strip()]
    else:
        raise ValueError("disabled_models 必须是字符串列表")
    cfg["disabled_models"] = disabled
    if default_img in disabled:
        raise ValueError("禁止停用当前默认生图模型 %s，请先切换默认生图模型" % default_img)

    # Validate every float configuration value with math.isfinite()
    for key, default in DEFAULTS.items():
        if isinstance(default, float):
            val = cfg.get(key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                raise ValueError("%s 必须是有限数字（不允许 NaN/Infinity）" % key)
            cfg[key] = float(val)
    if cfg["work_credit_per_image"] < 0:
        raise ValueError("工作模式单次积分估算值不能为负数")

    cfg["cors_allow_origins"] = _normalize_cors_origins(cfg.get("cors_allow_origins"), strict=True)


def _persist_locked(new: dict[str, Any]) -> None:
    """Atomically write config to disk while holding _write_lock (not _cache_lock)."""
    global _corrupt_on_load
    cfg_path = CONFIG_PATH
    parent = os.path.dirname(cfg_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (cfg_path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _atomic_replace(tmp, cfg_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    stamp = _config_stat()
    with _cache_lock:
        _corrupt_on_load = False
        _publish_cache(new, stamp, cfg_path)


def update(changes: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Atomically load, merge, validate, and persist changes under _write_lock.

    Returns (new_config, changed_keys).
    """
    with _write_lock:
        current = load()
        new = _copy_cfg(current)
        for key, value in (changes or {}).items():
            if key not in DEFAULTS:
                continue
            try:
                new[key] = _coerce(key, value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("%s 的值无效: %r" % (key, value)) from exc
        validate(new)
        changed = [k for k in DEFAULTS if new[k] != current[k]]
        _persist_locked(new)
        return _copy_cfg(new), changed


def mutate(fn: Callable[[dict[str, Any]], Any]) -> tuple[dict[str, Any], list[str]]:
    """Atomically read-modify-validate-persist config via callback fn(cfg) under _write_lock.

    ``fn`` receives a mutable copy of the current config. It may mutate ``cfg``
    in-place (returning None) or return a replacement dict. Returns
    ``(new_config, changed_keys)``.
    """
    with _write_lock:
        current = load()
        candidate = _copy_cfg(current)
        result = fn(candidate)
        if isinstance(result, dict):
            candidate = _copy_cfg(result)
        new: dict[str, Any] = {}
        for key in DEFAULTS:
            val = candidate.get(key, current[key])
            try:
                new[key] = _coerce(key, val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("%s 的值无效: %r" % (key, val)) from exc
        validate(new)
        changed = [k for k in DEFAULTS if new[k] != current[k]]
        _persist_locked(new)
        return _copy_cfg(new), changed


def reset() -> dict[str, Any]:
    """Explicitly overwrite config.json with DEFAULTS (clears _corrupt_on_load)."""
    with _write_lock:
        new = _copy_cfg(DEFAULTS)
        validate(new)
        _persist_locked(new)
        return _copy_cfg(new)


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)


def ensure_browser_profile_dir() -> str:
    """Create the persistent browser profile directory and return its path."""
    os.makedirs(BROWSER_PROFILE_DIR, exist_ok=True)
    return BROWSER_PROFILE_DIR
