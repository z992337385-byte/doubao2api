"""doubao2api — paths, version and the persisted service configuration.

Everything the admin UI can change lives in ``config.json`` next to this file.
Unknown keys are ignored and missing keys fall back to DEFAULTS, so an old or
hand-edited file never stops the service from starting.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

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
}

ALLOWED_FREE_QUOTA_ACTIONS = {"fail_fast", "fallback_work", "try_anyway"}

ALLOWED_RATIOS = {
    "", "auto", "1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "9:21", "21:9",
}

# Keys that only take effect after the browser restarts.
RESTART_WORKER_KEYS = {"pages", "headless"}
# Keys that only take effect after the whole app restarts.
RESTART_APP_KEYS = {"host", "port"}

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_cache_stamp: tuple[int, int] | None = None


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


def _coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    if isinstance(default, list):
        return [str(v) for v in (value or [])]
    return "" if value is None else str(value)


def load() -> dict[str, Any]:
    global _cache, _cache_stamp
    with _lock:
        # Hand edits / external rewrites of config.json win over the in-memory copy
        # without re-reading and hashing the file on every request.
        stamp = _config_stat()
        if stamp is None:
            # Unreadable right now (atomic replace in flight): keep serving the cache
            # instead of silently falling back to DEFAULTS.
            if _cache is not None:
                return dict(_cache)
            data = None
        elif _cache is not None and stamp == _cache_stamp:
            return dict(_cache)
        else:
            try:
                with open(CONFIG_PATH, "rb") as f:
                    data = f.read()
                    st = os.fstat(f.fileno())
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                if _cache is not None:
                    return dict(_cache)
                data = None
        cfg = dict(DEFAULTS)
        if data is not None:
            try:
                raw = json.loads(data.decode("utf-8"))
                for key, value in (raw or {}).items():
                    if key in DEFAULTS:
                        try:
                            cfg[key] = _coerce(key, value)
                        except (TypeError, ValueError):
                            pass
            except ValueError:
                pass
        _cache = cfg
        _cache_stamp = stamp
        return dict(cfg)


def get(key: str) -> Any:
    return load()[key]


def validate(cfg: dict[str, Any]) -> None:
    if not 1 <= cfg["port"] <= 65535:
        raise ValueError("端口必须在 1-65535 之间")
    if not 1 <= cfg["pages"] <= 6:
        raise ValueError("标签页数量必须在 1-6 之间")
    if cfg["transport"] not in ("auto", "fetch", "ui"):
        raise ValueError("发送方式只能是 auto / fetch / ui")
    if cfg["default_reasoning_effort"] not in ("low", "medium", "high", "extra_high", "max"):
        raise ValueError("推理强度只能是 low / medium / high / extra_high / max")
    cfg["force_image_ratio"] = str(cfg.get("force_image_ratio") or "").strip()
    if cfg["force_image_ratio"] not in ALLOWED_RATIOS:
        raise ValueError("强制画面比例无效")
    if not 0 <= cfg["reuse_max_turns"] <= 200:
        raise ValueError("单对话轮换次数必须在 0-200 之间")
    for key in ("image_timeout", "chat_timeout"):
        if not 30 <= cfg[key] <= 900:
            raise ValueError("超时必须在 30-900 秒之间")
    if not 0 <= cfg["cooldown_seconds"] <= 3600:
        raise ValueError("冷却时间必须在 0-3600 秒之间")
    if cfg["free_quota_exhausted_action"] not in ALLOWED_FREE_QUOTA_ACTIONS:
        raise ValueError("免费额度用尽策略只能是 fail_fast / fallback_work / try_anyway")
    if cfg["work_credit_per_image"] < 0:
        raise ValueError("工作模式单次积分估算值不能为负数")


def update(changes: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Apply and persist changes. Returns (new config, changed keys)."""
    global _cache, _cache_stamp
    current = load()
    new = dict(current)
    for key, value in (changes or {}).items():
        if key not in DEFAULTS:
            continue
        try:
            new[key] = _coerce(key, value)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s 的值无效: %r" % (key, value)) from exc
    validate(new)
    changed = [k for k in DEFAULTS if new[k] != current[k]]
    with _lock:
        tmp = "%s.%d.%d.tmp" % (CONFIG_PATH, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(new, f, ensure_ascii=False, indent=2)
            _atomic_replace(tmp, CONFIG_PATH)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        _cache = dict(new)
        _cache_stamp = _config_stat()
    return dict(new), changed


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)


def ensure_browser_profile_dir() -> str:
    """Create the persistent browser profile directory and return its path."""
    os.makedirs(BROWSER_PROFILE_DIR, exist_ok=True)
    return BROWSER_PROFILE_DIR
