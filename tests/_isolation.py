"""Process-level path isolation helper for offline tests.

Import this module BEFORE importing ``telemetry``, ``doubao_server``, or
``doubao_worker`` so that module-level singletons never touch the workspace's
real ``config.json``, ``session.json``, ``data/``, or ``logs/``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app_config  # noqa: E402

_BOOT_TMP_DIR: str | None = None


def ensure_isolated_env() -> str:
    """Redirect app_config paths into a temporary directory once per test process."""
    global _BOOT_TMP_DIR
    if _BOOT_TMP_DIR is not None:
        return _BOOT_TMP_DIR
    tmp = tempfile.mkdtemp(prefix="doubao2api_test_boot_")
    _BOOT_TMP_DIR = tmp
    redirect_app_config(tmp)

    def _cleanup() -> None:
        try:
            mod = sys.modules.get("telemetry")
            if mod is not None:
                hub = getattr(mod, "logs", None)
                if hub is not None:
                    hub.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    atexit.register(_cleanup)
    return tmp


def redirect_app_config(base_dir: str) -> None:
    """Point all app_config paths at ``base_dir`` and clear the in-memory snapshot."""
    data_dir = os.path.join(base_dir, "data")
    log_dir = os.path.join(base_dir, "logs")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(log_dir, exist_ok=True)
    app_config.CONFIG_PATH = os.path.join(base_dir, "config.json")
    app_config.SESSION_PATH = os.path.join(base_dir, "session.json")
    app_config.DATA_DIR = data_dir
    app_config.LOG_DIR = log_dir
    app_config.BROWSER_PROFILE_DIR = os.path.join(data_dir, "browser_profile")
    reset_app_config_cache()


def reset_app_config_cache() -> None:
    """Reset module-level config caches so tests observe fresh disk state."""
    with app_config._cache_lock:
        app_config._cache = None
        app_config._cache_stamp = None
        app_config._snapshot = None
        app_config._corrupt_on_load = False


# Activate isolation immediately on import.
ensure_isolated_env()
