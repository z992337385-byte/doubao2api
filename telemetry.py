"""doubao2api — persistent logs, active request tracker, cooldown & usage stats."""

from __future__ import annotations

import asyncio
import atexit
import collections
import datetime as dt
import json
import logging
import os
import threading
import time
import weakref
from typing import Any, Callable

import app_config

MAX_MEM_LOGS = 1000
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_LOG_BACKUPS = 5
MAX_RECENT_REQUESTS = 150
MAX_PERSISTED_PROMPT_CHARS = 800
MAX_DAILY_DAYS = 60
MAX_USAGE_MODELS = 64
FLUSH_DEBOUNCE_SECONDS = 1.5
FLUSH_MAX_WAIT_SECONDS = 5.0

# Ascending cooldown ladder cap: even 8x of a long base never exceeds 1 hour.
COOLDOWN_MAX_SECONDS = 3600.0
# Concurrent tabs hitting risk control within this window count as one wave,
# not multiple consecutive escalations.
COOLDOWN_DEBOUNCE_SECONDS = 15.0
# Halve consecutive_risk_hits every 6 hours without risk control (persists across restarts).
RISK_DECAY_INTERVAL_SECONDS = 6 * 3600.0
# Require >= 3 consecutive successful requests to reset consecutive_risk_hits to 0.
RISK_RESET_OK_THRESHOLD = 3
# Exponential backoff ladder for fetch-channel 710022004 risk bypass (seconds).
FETCH_RISK_BACKOFF_STEPS = (1800.0, 3600.0, 7200.0, 14400.0)

_logger = logging.getLogger("doubao2api.telemetry")


def _today_str(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")


def _time_str(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def _emit_internal_error(source: str, message: str) -> None:
    _logger.error("[%s] %s", source, message)
    hub = globals().get("logs")
    if hub is not None:
        try:
            hub.error(source, message)
        except Exception:
            pass


def _emit_internal_warn(source: str, message: str) -> None:
    _logger.warning("[%s] %s", source, message)
    hub = globals().get("logs")
    if hub is not None:
        try:
            hub.warn(source, message)
        except Exception:
            pass


def _backup_corrupt_file(path: str, raw_bytes: bytes) -> str | None:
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
            except OSError:
                return None
    return None


def _load_json_safe(path: str, *, expected_type: type, source: str) -> Any | None:
    """Load JSON safely; on corruption back up to .corrupt.<ts> and log ERROR without wiping."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            raw_bytes = f.read()
    except OSError as exc:
        _emit_internal_error(source, "读取 %s 失败: %s" % (os.path.basename(path), exc))
        return None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, expected_type):
            raise ValueError("expected %s, got %s" % (expected_type.__name__, type(parsed).__name__))
        return parsed
    except (UnicodeDecodeError, ValueError) as exc:
        backup = _backup_corrupt_file(path, raw_bytes)
        _emit_internal_error(
            source,
            "持久化文件 %s 损坏（%s），已备份至 %s，未静默覆盖原文件"
            % (os.path.basename(path), exc, os.path.basename(backup) if backup else "<备份失败>"),
        )
        return None


def _atomic_write_json(path: str, data: Any, *, compact: bool = False) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        app_config._atomic_replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class _DebouncedPersister:
    """Coalesces frequent JSON writes into lock-free background flushes with atexit safety."""

    def __init__(
        self,
        *,
        name: str,
        snapshot_fn: Callable[[], Any],
        write_fn: Callable[[Any], None],
        delay_s: float = FLUSH_DEBOUNCE_SECONDS,
        max_wait_s: float = FLUSH_MAX_WAIT_SECONDS,
    ) -> None:
        self._name = name
        self._snapshot_fn = snapshot_fn
        self._write_fn = write_fn
        self._delay_s = max(0.05, float(delay_s))
        self._max_wait_s = max(self._delay_s, float(max_wait_s))
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._wake = threading.Event()
        self._dirty = False
        self._dirty_since = 0.0
        self._last_mark = 0.0
        self._thread: threading.Thread | None = None

        ref = weakref.ref(self)

        def _atexit_flush() -> None:
            inst = ref()
            if inst is not None:
                try:
                    inst.flush()
                except Exception:
                    pass

        atexit.register(_atexit_flush)

    def mark_dirty(self) -> None:
        now = time.monotonic()
        with self._state_lock:
            if not self._dirty:
                self._dirty = True
                self._dirty_since = now
            self._last_mark = now
            if self._thread is None or not self._thread.is_alive():
                t = threading.Thread(target=self._loop, name=self._name, daemon=True)
                self._thread = t
                t.start()
        self._wake.set()

    def _loop(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            while True:
                with self._state_lock:
                    if not self._dirty:
                        break
                    now = time.monotonic()
                    debounce_left = self._delay_s - (now - self._last_mark)
                    max_left = self._max_wait_s - (now - self._dirty_since)
                    wait_s = min(debounce_left, max_left)
                if wait_s > 0.0:
                    self._wake.wait(timeout=wait_s)
                    self._wake.clear()
                    continue
                self.flush()

    def flush(self) -> None:
        with self._write_lock:
            with self._state_lock:
                if not self._dirty:
                    return
                self._dirty = False
                self._dirty_since = 0.0
            try:
                payload = self._snapshot_fn()
                self._write_fn(payload)
            except OSError:
                # Re-mark dirty so a transient disk/sharing error retries on next cycle.
                with self._state_lock:
                    if not self._dirty:
                        self._dirty = True
                        self._dirty_since = time.monotonic()
                    self._last_mark = time.monotonic()


class _LogSubscription:
    """Handle returned by LogHub.subscribe(loop, queue) for thread-safe async delivery."""

    __slots__ = ("loop", "queue")

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.loop = loop
        self.queue = queue


class LogHub:
    """In-memory ring buffer + persistent rotating file log, queryable & subscribable by UI."""

    def __init__(self, log_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._file_lock = threading.Lock()
        self._seq = 0
        self._closed = False
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_MEM_LOGS)
        self._subscribers: set[_LogSubscription] = set()
        if log_dir is None:
            app_config.ensure_dirs()
            target_dir = app_config.LOG_DIR
        else:
            os.makedirs(log_dir, exist_ok=True)
            target_dir = log_dir
        self._file_path = os.path.join(target_dir, "doubao2api.log")
        self._fp: Any = None
        self._rotate_failures = 0
        self._rotate_retry_after = 0.0

        ref = weakref.ref(self)

        def _atexit_close() -> None:
            inst = ref()
            if inst is not None:
                try:
                    inst._close_file()
                except Exception:
                    pass

        atexit.register(_atexit_close)

    @staticmethod
    def _deliver_drop_oldest(queue: Any, entry: dict[str, Any]) -> None:
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(entry)
            except Exception:
                pass
        except Exception:
            pass

    def subscribe(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any]],
    ) -> _LogSubscription:
        """Register an asyncio (loop, queue) subscriber for real-time log entries."""
        sub = _LogSubscription(loop, queue)
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: Any) -> None:
        """Remove a subscriber handle (idempotent)."""
        if sub is None:
            return
        with self._lock:
            if isinstance(sub, _LogSubscription):
                self._subscribers.discard(sub)
            else:
                to_drop = [s for s in self._subscribers if s.queue is sub]
                for s in to_drop:
                    self._subscribers.discard(s)

    def emit(self, level: str, source: str, message: str) -> dict[str, Any]:
        now = time.time()
        lvl = (level or "INFO").upper()
        src = (source or "app").lower()
        msg = str(message).rstrip()
        t_str = _time_str(now)

        with self._cond:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": round(now, 3),
                "time": t_str,
                "level": lvl,
                "source": src,
                "message": msg,
            }
            self._entries.append(entry)
            subs = list(self._subscribers)
            self._cond.notify_all()

        # Deliver to async SSE subscribers completely outside self._cond.
        if subs:
            dead: list[_LogSubscription] = []
            for sub in subs:
                try:
                    if sub.loop.is_closed():
                        dead.append(sub)
                        continue
                    sub.loop.call_soon_threadsafe(self._deliver_drop_oldest, sub.queue, dict(entry))
                except RuntimeError:
                    dead.append(sub)
                except Exception:
                    pass
            if dead:
                with self._lock:
                    for sub in dead:
                        self._subscribers.discard(sub)

        # Disk I/O and log rotation run under independent _file_lock outside self._cond.
        self._write_file(t_str, lvl, src, msg)

        try:
            print("[%s] [%s] [%s] %s" % (t_str[11:], lvl, src, msg), flush=True)
        except Exception:
            pass
        return entry

    def info(self, source: str, message: str) -> None:
        self.emit("INFO", source, message)

    def warn(self, source: str, message: str) -> None:
        self.emit("WARN", source, message)

    def error(self, source: str, message: str) -> None:
        self.emit("ERROR", source, message)

    def _close_file_locked(self) -> None:
        if self._fp is not None:
            try:
                self._fp.flush()
            except Exception:
                pass
            try:
                self._fp.close()
            except Exception:
                pass
            self._fp = None

    def _close_file(self) -> None:
        with self._file_lock:
            self._close_file_locked()

    def _ensure_open_locked(self) -> Any:
        if self._fp is not None and not self._fp.closed:
            return self._fp
        parent = os.path.dirname(self._file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fp = open(self._file_path, "a", encoding="utf-8")
        return self._fp

    @staticmethod
    def _replace_with_backoff(src: str, dst: str, retries: int = 4) -> None:
        last_exc: PermissionError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(src, dst)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.02 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc

    def _rotate_files_locked(self) -> None:
        now_mono = time.monotonic()
        if self._rotate_retry_after > now_mono:
            return
        self._close_file_locked()
        try:
            for idx in range(MAX_LOG_BACKUPS, 1, -1):
                src = "%s.%d" % (self._file_path, idx - 1)
                dst = "%s.%d" % (self._file_path, idx)
                if os.path.exists(src):
                    self._replace_with_backoff(src, dst)
            if os.path.exists(self._file_path):
                self._replace_with_backoff(self._file_path, "%s.1" % self._file_path)
            self._rotate_failures = 0
            self._rotate_retry_after = 0.0
        except PermissionError:
            # Back off and keep logging instead of permanently disabling rotation.
            self._rotate_failures = min(self._rotate_failures + 1, 6)
            backoff_s = min(30.0, 1.0 * (2 ** (self._rotate_failures - 1)))
            self._rotate_retry_after = time.monotonic() + backoff_s
        except OSError:
            self._rotate_failures = min(self._rotate_failures + 1, 6)
            backoff_s = min(30.0, 1.0 * (2 ** (self._rotate_failures - 1)))
            self._rotate_retry_after = time.monotonic() + backoff_s

    def _write_file(self, t_str: str, lvl: str, src: str, msg: str) -> None:
        line = "%s [%s] [%s] %s\n" % (t_str, lvl, src, msg)
        with self._file_lock:
            for attempt in range(2):
                try:
                    fp = self._ensure_open_locked()
                    try:
                        size = os.fstat(fp.fileno()).st_size
                    except OSError:
                        size = fp.tell()
                    if size >= MAX_LOG_BYTES:
                        self._rotate_files_locked()
                        fp = self._ensure_open_locked()
                    fp.write(line)
                    fp.flush()
                    return
                except PermissionError:
                    self._close_file_locked()
                    if attempt == 0:
                        time.sleep(0.02)
                except OSError:
                    self._close_file_locked()
                    return

    def query(self, *, since_seq: int = 0, level: str = "", source: str = "",
              q: str = "", limit: int = 300) -> dict[str, Any]:
        lvl = (level or "").upper()
        src = (source or "").lower()
        needle = (q or "").strip().lower()
        with self._lock:
            items = list(self._entries)
            latest = self._seq
        reset = since_seq > latest
        effective_since = 0 if reset else since_seq
        out = []
        for e in items:
            if e["seq"] <= effective_since:
                continue
            if lvl and lvl != "ALL" and e["level"] != lvl:
                continue
            if src and src != "all" and e["source"] != src:
                continue
            if needle and needle not in e["message"].lower() and needle not in e["source"]:
                continue
            out.append(e)
        if limit > 0 and len(out) > limit:
            out = out[-limit:]
        return {"entries": out, "latest_seq": latest, "reset": reset}

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def close(self) -> None:
        with self._cond:
            self._closed = True
            subs = list(self._subscribers)
            self._cond.notify_all()
        for sub in subs:
            try:
                if not sub.loop.is_closed():
                    sub.loop.call_soon_threadsafe(self._deliver_drop_oldest, sub.queue, None)
            except Exception:
                pass
        self._close_file()

    def reopen(self) -> None:
        with self._cond:
            self._closed = False

    def wait_for_new(self, since_seq: int, timeout: float = 15.0) -> list[dict[str, Any]]:
        with self._cond:
            if self._closed:
                return []
            if since_seq > self._seq:
                return list(self._entries)
            if self._seq <= since_seq:
                self._cond.wait(timeout=timeout)
            if self._closed:
                return []
            if since_seq > self._seq:
                return list(self._entries)
            return [e for e in self._entries if e["seq"] > since_seq]

    def clear(self) -> int:
        """Clear in-memory log entries and return the latest sequence number."""
        with self._lock:
            self._entries.clear()
            return self._seq


class CooldownState:
    """Persisted upstream risk-control cooldown & fetch-channel backoff state."""

    def __init__(self, data_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""
        self._cooldown_code: int | str | None = None
        self._cooldown_hits: int = 0
        self._consecutive_risk_hits: int = 0
        self._last_risk_at: float = 0.0
        self._consecutive_ok_since_risk: int = 0
        self._last_cooldown_trigger_at: float = 0.0
        self._fetch_blocked_until: float = 0.0
        self._fetch_risk_hits: int = 0
        self._fetch_risk_reason: str = ""
        self._last_fetch_risk_at: float = 0.0
        if data_dir is None:
            app_config.ensure_dirs()
            base_dir = app_config.DATA_DIR
        else:
            os.makedirs(data_dir, exist_ok=True)
            base_dir = data_dir
        self._path = os.path.join(base_dir, "cooldown_state.json")
        self._load()

    def _apply_risk_decay_locked(self, now: float) -> bool:
        """Halve consecutive_risk_hits for each 6-hour risk-free period."""
        if self._consecutive_risk_hits <= 0 or self._last_risk_at <= 0.0:
            return False
        elapsed = now - self._last_risk_at
        if elapsed < RISK_DECAY_INTERVAL_SECONDS:
            return False
        periods = int(elapsed // RISK_DECAY_INTERVAL_SECONDS)
        if periods <= 0:
            return False
        new_hits = self._consecutive_risk_hits >> min(periods, 30)
        self._consecutive_risk_hits = new_hits
        if new_hits <= 0:
            self._last_risk_at = 0.0
            self._consecutive_ok_since_risk = 0
        else:
            self._last_risk_at += periods * RISK_DECAY_INTERVAL_SECONDS
        return True

    def _load(self) -> None:
        """Restore unexpired cooldown & fetch backoff state across restarts."""
        raw = _load_json_safe(self._path, expected_type=dict, source="telemetry")
        if raw is None:
            return
        try:
            until = float(raw.get("cooldown_until") or 0.0)
            hits = int(raw.get("cooldown_hits") or 0)
            consec = int(raw.get("consecutive_risk_hits") or 0)
            last_risk_at = float(raw.get("last_risk_at") or 0.0)
            consec_ok = int(raw.get("consecutive_ok_since_risk") or 0)
            fetch_until = float(raw.get("fetch_blocked_until") or 0.0)
            fetch_hits = int(raw.get("fetch_risk_hits") or 0)
            last_fetch_at = float(raw.get("last_fetch_risk_at") or 0.0)
            saved_at = float(raw.get("saved_at") or 0.0)
        except (TypeError, ValueError):
            return

        now = time.time()
        dirty = False
        with self._lock:
            self._cooldown_until = until
            self._cooldown_hits = max(0, hits)
            self._consecutive_risk_hits = max(0, consec)
            # Backwards-compat for legacy files lacking last_risk_at
            self._last_risk_at = last_risk_at if last_risk_at > 0.0 else (saved_at if self._consecutive_risk_hits > 0 else 0.0)
            self._consecutive_ok_since_risk = max(0, consec_ok)
            self._cooldown_reason = str(raw.get("cooldown_reason") or "")
            self._cooldown_code = raw.get("cooldown_code")
            self._fetch_blocked_until = max(0.0, fetch_until)
            self._fetch_risk_hits = max(0, fetch_hits)
            self._fetch_risk_reason = str(raw.get("fetch_risk_reason") or "")
            self._last_fetch_risk_at = max(0.0, last_fetch_at)

            if self._apply_risk_decay_locked(now):
                dirty = True
            if self._cooldown_until > 0.0 and self._cooldown_until <= now:
                # Expired while down: keep counters, drop the window.
                self._cooldown_until = 0.0
                self._cooldown_reason = ""
                self._cooldown_code = None
                dirty = True
            if dirty:
                self._save_locked()

    def _save_locked(self) -> None:
        payload = {
            "cooldown_until": self._cooldown_until,
            "cooldown_reason": self._cooldown_reason,
            "cooldown_code": self._cooldown_code,
            "cooldown_hits": self._cooldown_hits,
            "consecutive_risk_hits": self._consecutive_risk_hits,
            "last_risk_at": self._last_risk_at,
            "consecutive_ok_since_risk": self._consecutive_ok_since_risk,
            "fetch_blocked_until": self._fetch_blocked_until,
            "fetch_risk_hits": self._fetch_risk_hits,
            "fetch_risk_reason": self._fetch_risk_reason,
            "last_fetch_risk_at": self._last_fetch_risk_at,
            "saved_at": int(time.time()),
        }
        try:
            _atomic_write_json(self._path, payload, compact=False)
        except OSError:
            pass

    @staticmethod
    def _escalate(base: float, consecutive_hits: int) -> float:
        """Gentle ladder: 1x, 3x, then 8x for every further consecutive hit."""
        if consecutive_hits <= 1:
            factor = 1.0
        elif consecutive_hits == 2:
            factor = 3.0
        else:
            factor = 8.0
        return min(float(COOLDOWN_MAX_SECONDS), float(base) * factor)

    def trigger_cooldown(
        self,
        seconds: float,
        reason: str,
        code: int | str | None = None,
        escalate: bool = True,
    ) -> float:
        """Open (or extend) the cooldown gate. Returns the effective seconds."""
        if seconds <= 0:
            return 0.0
        now = time.time()
        with self._lock:
            self._apply_risk_decay_locked(now)
            within_wave = (
                self._last_cooldown_trigger_at > 0.0
                and (now - self._last_cooldown_trigger_at) < COOLDOWN_DEBOUNCE_SECONDS
            )
            if not within_wave:
                if escalate:
                    self._consecutive_risk_hits += 1
                self._cooldown_hits += 1
                self._last_cooldown_trigger_at = now
            if escalate:
                self._last_risk_at = now
                self._consecutive_ok_since_risk = 0
                hits = max(1, self._consecutive_risk_hits)
                effective = self._escalate(seconds, hits)
            else:
                self._consecutive_ok_since_risk = 0
                effective = min(float(COOLDOWN_MAX_SECONDS), float(seconds))
            self._cooldown_until = max(self._cooldown_until, now + effective)
            self._cooldown_reason = reason
            self._cooldown_code = code
            self._save_locked()
            return float(effective)

    def clear_cooldown(self, *, clear_fetch_risk: bool = True) -> None:
        with self._lock:
            self._cooldown_until = 0.0
            self._cooldown_reason = ""
            self._cooldown_code = None
            self._consecutive_risk_hits = 0
            self._last_risk_at = 0.0
            self._consecutive_ok_since_risk = 0
            self._last_cooldown_trigger_at = 0.0
            if clear_fetch_risk:
                self._fetch_blocked_until = 0.0
                self._fetch_risk_hits = 0
                self._fetch_risk_reason = ""
                self._last_fetch_risk_at = 0.0
            self._save_locked()

    def record_fetch_risk(self, reason: str = "") -> float:
        """Record a fetch-channel risk hit with exponential backoff (1800->3600->7200->14400s).

        Returns the persisted ``blocked_until`` Unix epoch timestamp.
        """
        now = time.time()
        with self._lock:
            self._fetch_risk_hits += 1
            step_idx = min(self._fetch_risk_hits - 1, len(FETCH_RISK_BACKOFF_STEPS) - 1)
            duration = FETCH_RISK_BACKOFF_STEPS[step_idx]
            self._fetch_blocked_until = max(self._fetch_blocked_until, now + duration)
            self._fetch_risk_reason = str(reason or "")[:240]
            self._last_fetch_risk_at = now
            self._save_locked()
            return float(self._fetch_blocked_until)

    def fetch_blocked_remaining(self) -> float:
        """Return remaining seconds of fetch-channel bypass (0.0 if inactive)."""
        now = time.time()
        with self._lock:
            rem = self._fetch_blocked_until - now
            return float(rem) if rem > 0.0 else 0.0

    def reset_fetch_risk(self) -> None:
        """Clear persisted fetch-channel bypass window and risk counter."""
        with self._lock:
            self._fetch_blocked_until = 0.0
            self._fetch_risk_hits = 0
            self._fetch_risk_reason = ""
            self._last_fetch_risk_at = 0.0
            self._save_locked()

    def is_cooling_down(self) -> tuple[bool, float, str]:
        """Fast check for DoubaoWorker._loop(): (active, remaining_s, reason)."""
        now = time.time()
        with self._lock:
            rem = max(0.0, self._cooldown_until - now)
            if rem > 0.2:
                return True, round(rem, 1), self._cooldown_reason
            return False, 0.0, ""

    def record_success(self) -> None:
        """Count a healthy turn; reset consecutive_risk_hits after >= 3 consecutive successes."""
        now = time.time()
        with self._lock:
            decayed = self._apply_risk_decay_locked(now)
            dirty = decayed
            if self._consecutive_risk_hits > 0:
                self._consecutive_ok_since_risk += 1
                if self._consecutive_ok_since_risk >= RISK_RESET_OK_THRESHOLD:
                    self._consecutive_risk_hits = 0
                    self._consecutive_ok_since_risk = 0
                    self._last_risk_at = 0.0
                dirty = True
            if dirty:
                self._save_locked()

    def record_failure(self) -> None:
        """Break the consecutive-success streak on failed turns while risk hits are elevated."""
        with self._lock:
            if self._consecutive_risk_hits > 0 and self._consecutive_ok_since_risk > 0:
                self._consecutive_ok_since_risk = 0
                self._save_locked()

    def cooldown_status(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if self._apply_risk_decay_locked(now):
                self._save_locked()
            rem = max(0.0, self._cooldown_until - now)
            active = rem > 0.2
            fetch_rem = max(0.0, self._fetch_blocked_until - now)
            fetch_active = fetch_rem > 0.2
            return {
                "active": active,
                "remaining_s": round(rem, 1) if active else 0,
                "until": int(self._cooldown_until) if active else None,
                "reason": self._cooldown_reason if active else "",
                "code": self._cooldown_code if active else None,
                "total_hits": self._cooldown_hits,
                "consecutive_hits": self._consecutive_risk_hits,
                "consecutive_ok": self._consecutive_ok_since_risk,
                "fetch_blocked": fetch_active,
                "fetch_blocked_remaining_s": round(fetch_rem, 1) if fetch_active else 0,
                "fetch_blocked_until": int(self._fetch_blocked_until) if fetch_active else None,
                "fetch_risk_hits": self._fetch_risk_hits,
            }


class RequestTracker:
    """Tracks live requests, recent history, quota state, and delegates cooldown."""

    def __init__(
        self,
        data_dir: str | None = None,
        *,
        cooldown_state: CooldownState | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._recent: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_RECENT_REQUESTS)
        self._free_quota_exhausted_date: str = ""
        self._free_quota_reason: str = ""
        self._free_quota_marked_at: int | None = None
        if data_dir is None:
            app_config.ensure_dirs()
            base_dir = app_config.DATA_DIR
        else:
            os.makedirs(data_dir, exist_ok=True)
            base_dir = data_dir
        self._recent_path = os.path.join(base_dir, "recent_requests.json")
        self._quota_path = os.path.join(base_dir, "quota_state.json")
        self._cooldown = cooldown_state if cooldown_state is not None else CooldownState(data_dir=base_dir)
        self.cooldown = self._cooldown
        self._cooldown_path = self._cooldown._path
        self._recent_persister = _DebouncedPersister(
            name="telemetry-recent-flush",
            snapshot_fn=self._snapshot_recent_for_disk,
            write_fn=self._write_recent_disk,
            delay_s=FLUSH_DEBOUNCE_SECONDS,
        )
        self._load_recent()
        self._load_quota()

    def _load_recent(self) -> None:
        items = _load_json_safe(self._recent_path, expected_type=list, source="telemetry")
        if not isinstance(items, list):
            return
        with self._lock:
            for item in items[-MAX_RECENT_REQUESTS:]:
                if isinstance(item, dict):
                    self._recent.append(item)

    def _snapshot_recent_for_disk(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        out: list[dict[str, Any]] = []
        for item in items:
            d = dict(item)
            if "prompt_full" in d and isinstance(d["prompt_full"], str):
                d["prompt_full"] = d["prompt_full"][:MAX_PERSISTED_PROMPT_CHARS]
            out.append(d)
        return out

    def _write_recent_disk(self, payload: list[dict[str, Any]]) -> None:
        _atomic_write_json(self._recent_path, payload, compact=True)

    def flush(self) -> None:
        """Immediately flush any pending recent_requests.json changes to disk."""
        self._recent_persister.flush()

    # -- cooldown (delegated to CooldownState) -----------------------------

    def trigger_cooldown(
        self,
        seconds: float,
        reason: str,
        code: int | str | None = None,
        escalate: bool = True,
    ) -> float:
        return self._cooldown.trigger_cooldown(seconds, reason, code=code, escalate=escalate)

    def clear_cooldown(self, *, clear_fetch_risk: bool = True) -> None:
        self._cooldown.clear_cooldown(clear_fetch_risk=clear_fetch_risk)

    def cooldown_status(self) -> dict[str, Any]:
        return self._cooldown.cooldown_status()

    def is_cooling_down(self) -> tuple[bool, float, str]:
        return self._cooldown.is_cooling_down()

    def record_fetch_risk(self, reason: str = "") -> float:
        return self._cooldown.record_fetch_risk(reason)

    def fetch_blocked_remaining(self) -> float:
        return self._cooldown.fetch_blocked_remaining()

    def reset_fetch_risk(self) -> None:
        self._cooldown.reset_fetch_risk()

    # -- daily free image quota tracking -----------------------------------

    def _load_quota(self) -> None:
        raw = _load_json_safe(self._quota_path, expected_type=dict, source="telemetry")
        if raw is None:
            return
        date_str = str(raw.get("exhausted_date") or "").strip()
        if date_str == _today_str():
            with self._lock:
                self._free_quota_exhausted_date = date_str
                self._free_quota_reason = str(raw.get("reason") or "")
                self._free_quota_marked_at = raw.get("marked_at")
        elif date_str:
            # Stale date from an earlier day: clean up persisted file.
            with self._lock:
                self._save_quota_locked()

    def _save_quota_locked(self) -> None:
        payload = {
            "exhausted_date": self._free_quota_exhausted_date,
            "reason": self._free_quota_reason,
            "marked_at": self._free_quota_marked_at,
        }
        try:
            _atomic_write_json(self._quota_path, payload, compact=False)
        except OSError:
            pass

    def mark_free_quota_exhausted(self, reason: str = "") -> dict[str, Any]:
        today = _today_str()
        now = int(time.time())
        with self._lock:
            self._free_quota_exhausted_date = today
            self._free_quota_reason = (reason or "豆包账号今日免费生图额度已用完")[:260]
            self._free_quota_marked_at = now
            self._save_quota_locked()
        return self.free_quota_status()

    def clear_free_quota_exhausted(self) -> dict[str, Any]:
        with self._lock:
            self._free_quota_exhausted_date = ""
            self._free_quota_reason = ""
            self._free_quota_marked_at = None
            self._save_quota_locked()
        return self.free_quota_status()

    def free_quota_status(self) -> dict[str, Any]:
        today = _today_str()
        with self._lock:
            exhausted = bool(self._free_quota_exhausted_date == today)
            return {
                "exhausted": exhausted,
                "date": today if exhausted else "",
                "reason": self._free_quota_reason if exhausted else "",
                "marked_at": self._free_quota_marked_at if exhausted else None,
            }

    # -- active & recent requests ------------------------------------------

    def start(self, *, req_id: str, kind: str, model: str, backend: str,
              ratio: str = "auto", prompt: str = "") -> None:
        raw_prompt = (prompt or "").strip()
        preview = " ".join(raw_prompt.split())[:90]
        now = time.time()
        with self._lock:
            self._active[req_id] = {
                "id": req_id,
                "kind": kind,         # image | work | chat
                "model": model,
                "backend": backend,
                "ratio": ratio,
                "prompt_preview": preview,
                "prompt_full": raw_prompt[:MAX_PERSISTED_PROMPT_CHARS],
                "started_at": now,
                "started_time": _time_str(now),
            }

    def finish(self, req_id: str, *, status: str, http_status: int,
               transport: str = "", images_count: int = 0,
               credits_est: float = 0.0, error: str = "",
               kind: str | None = None, model: str | None = None,
               backend: str | None = None) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            base = self._active.pop(req_id, None) or {
                "id": req_id,
                "kind": "unknown",
                "model": "",
                "backend": "",
                "ratio": "auto",
                "prompt_preview": "",
                "prompt_full": "",
                "started_at": now,
                "started_time": _time_str(now),
            }
            dur = max(0.0, round(now - base["started_at"], 2))
            err_raw = (error or "").strip()
            prompt_full = (base.get("prompt_full") or base["prompt_preview"])[:MAX_PERSISTED_PROMPT_CHARS]
            rec = {
                "id": req_id,
                "kind": kind if kind is not None else base["kind"],
                "model": model if model is not None else base["model"],
                "backend": backend if backend is not None else base["backend"],
                "ratio": base["ratio"],
                "prompt_preview": base["prompt_preview"],
                "prompt_full": prompt_full,
                "status": status,               # ok | error | rate_limited | cancelled
                "http_status": http_status,
                "transport": transport or "-",
                "duration_s": dur,
                "images_count": images_count,
                "credits_est": round(credits_est, 2),
                "error": err_raw[:240],
                "error_full": err_raw[:1000],
                "started_time": base["started_time"],
                "finished_at": int(now),
                "finished_time": _time_str(now),
            }
            self._recent.append(rec)

        # Debounced persistence & cooldown counter updates run outside self._lock.
        self._recent_persister.mark_dirty()
        if status == "ok":
            self._cooldown.record_success()
        elif status in ("error", "rate_limited"):
            self._cooldown.record_failure()
        return rec

    def reap_stale_active(self, max_age_s: float = 600.0) -> list[dict[str, Any]]:
        """Reap active requests older than max_age_s into recent history as timed-out errors."""
        now = time.time()
        cutoff = max(1.0, float(max_age_s))
        reaped: list[dict[str, Any]] = []
        with self._lock:
            stale_ids = [
                rid for rid, item in self._active.items()
                if (now - float(item.get("started_at") or now)) > cutoff
            ]
            for rid in stale_ids:
                base = self._active.pop(rid, None)
                if base is None:
                    continue
                dur = max(0.0, round(now - float(base.get("started_at") or now), 2))
                err_msg = "请求活跃超过 %.0fs 未结束，已自动回收僵尸记录" % cutoff
                rec = {
                    "id": rid,
                    "kind": base.get("kind") or "unknown",
                    "model": base.get("model") or "",
                    "backend": base.get("backend") or "",
                    "ratio": base.get("ratio") or "auto",
                    "prompt_preview": base.get("prompt_preview") or "",
                    "prompt_full": (base.get("prompt_full") or base.get("prompt_preview") or "")[:MAX_PERSISTED_PROMPT_CHARS],
                    "status": "error",
                    "http_status": 504,
                    "transport": "-",
                    "duration_s": dur,
                    "images_count": 0,
                    "credits_est": 0.0,
                    "error": err_msg[:240],
                    "error_full": err_msg[:1000],
                    "started_time": base.get("started_time") or _time_str(now),
                    "finished_at": int(now),
                    "finished_time": _time_str(now),
                }
                self._recent.append(rec)
                reaped.append(rec)
        if reaped:
            self._recent_persister.mark_dirty()
            _emit_internal_warn("telemetry", "已自动回收 %d 条超时僵尸活跃请求记录" % len(reaped))
        return reaped

    def get_request(self, req_id: str) -> dict[str, Any] | None:
        """Fetch full details for a single active or recent request by ID."""
        if not req_id:
            return None
        now = time.time()
        with self._lock:
            active_item = self._active.get(req_id)
            if active_item is not None:
                d = dict(active_item)
                d["elapsed_s"] = round(now - float(active_item.get("started_at") or now), 1)
                d.setdefault("status", "active")
                return d
            for item in reversed(self._recent):
                if item.get("id") == req_id:
                    return dict(item)
        return None

    @staticmethod
    def _strip_heavy_fields(item: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in item.items() if k not in ("prompt_full", "error_full")}

    def list_recent(self, limit: int = 150, summary_only: bool = False) -> list[dict[str, Any]]:
        """Return up to ``limit`` (max 150) recent requests, newest first."""
        eff_limit = int(limit)
        if eff_limit <= 0:
            return []
        eff_limit = min(MAX_RECENT_REQUESTS, eff_limit)
        with self._lock:
            items = list(self._recent)[-eff_limit:]
        items.reverse()
        if summary_only:
            return [self._strip_heavy_fields(item) for item in items]
        return [dict(item) for item in items]

    def snapshot(self, limit_recent: int = 150, summary_only: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            active = []
            for item in self._active.values():
                d = self._strip_heavy_fields(item) if summary_only else dict(item)
                d["elapsed_s"] = round(now - item["started_at"], 1)
                active.append(d)
        recent = self.list_recent(limit=limit_recent, summary_only=summary_only)
        return {
            "cooldown": self.cooldown_status(),
            "free_quota": self.free_quota_status(),
            "active": active,
            "recent": recent,
        }

    def clear_recent(self) -> None:
        with self._lock:
            self._recent.clear()
        self._recent_persister.mark_dirty()
        self._recent_persister.flush()


class UsageStore:
    """Persists daily and per-model usage metrics in data/usage.json."""

    def __init__(self, data_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        if data_dir is None:
            app_config.ensure_dirs()
            base_dir = app_config.DATA_DIR
        else:
            os.makedirs(data_dir, exist_ok=True)
            base_dir = data_dir
        self._path = os.path.join(base_dir, "usage.json")
        self._data = self._empty()
        self._persister = _DebouncedPersister(
            name="telemetry-usage-flush",
            snapshot_fn=self._snapshot_for_disk,
            write_fn=self._write_disk,
            delay_s=FLUSH_DEBOUNCE_SECONDS,
        )
        self._load()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "totals": {
                "requests": 0,
                "ok": 0,
                "errors": 0,
                "free_images": 0,
                "work_images": 0,
                "free_req": 0,
                "work_req": 0,
                "chat_turns": 0,
                "credits_est": 0.0,
                "duration_sum_s": 0.0,
            },
            "daily": {},
            "by_model": {},
        }

    @staticmethod
    def _empty_day() -> dict[str, Any]:
        return {
            "requests": 0,
            "ok": 0,
            "errors": 0,
            "free_images": 0,
            "work_images": 0,
            "free_req": 0,
            "work_req": 0,
            "chat_turns": 0,
            "credits_est": 0.0,
            "duration_sum_s": 0.0,
        }

    @staticmethod
    def _empty_model(m_key: str, kind: str = "other") -> dict[str, Any]:
        return {
            "model": m_key,
            "kind": kind,
            "requests": 0,
            "ok": 0,
            "errors": 0,
            "images": 0,
            "credits_est": 0.0,
            "duration_sum_s": 0.0,
            "last_used_at": None,
        }

    @classmethod
    def _normalize_counter_row(cls, row: dict[str, Any]) -> dict[str, Any]:
        out = cls._empty_day()
        out.update(row)
        # Backwards compatibility for historical rows saved before free_req/work_req existed.
        if "free_req" not in row:
            out["free_req"] = int(row.get("free_images") or 0)
        if "work_req" not in row:
            out["work_req"] = int(row.get("work_images") or 0)
        return out

    @classmethod
    def _cap_by_model(cls, raw_by_model: dict[str, Any]) -> dict[str, dict[str, Any]]:
        valid_entries: dict[str, dict[str, Any]] = {}
        for k, v in raw_by_model.items():
            if isinstance(v, dict):
                item = cls._empty_model(str(k), str(v.get("kind") or "other"))
                item.update(v)
                item["model"] = str(k)
                valid_entries[str(k)] = item
        if len(valid_entries) <= MAX_USAGE_MODELS:
            return valid_entries

        # Keep top (MAX_USAGE_MODELS - 1) non-"other" entries by request count, fold rest into "other".
        other_rec = valid_entries.pop("other", None) or cls._empty_model("other", "other")
        ranked = sorted(
            valid_entries.items(),
            key=lambda kv: int(kv[1].get("requests") or 0),
            reverse=True,
        )
        kept = dict(ranked[: MAX_USAGE_MODELS - 1])
        for _, overflow in ranked[MAX_USAGE_MODELS - 1:]:
            other_rec["requests"] += int(overflow.get("requests") or 0)
            other_rec["ok"] += int(overflow.get("ok") or 0)
            other_rec["errors"] += int(overflow.get("errors") or 0)
            other_rec["images"] += int(overflow.get("images") or 0)
            other_rec["credits_est"] = round(
                float(other_rec.get("credits_est") or 0.0) + float(overflow.get("credits_est") or 0.0),
                2,
            )
            other_rec["duration_sum_s"] = round(
                float(other_rec.get("duration_sum_s") or 0.0) + float(overflow.get("duration_sum_s") or 0.0),
                2,
            )
            lu = overflow.get("last_used_at")
            if lu is not None and (other_rec["last_used_at"] is None or lu > other_rec["last_used_at"]):
                other_rec["last_used_at"] = lu
        kept["other"] = other_rec
        return kept

    def _load(self) -> None:
        raw = _load_json_safe(self._path, expected_type=dict, source="telemetry")
        if raw is None:
            return
        base = self._empty()
        if isinstance(raw.get("totals"), dict):
            base["totals"] = self._normalize_counter_row(raw["totals"])
        if isinstance(raw.get("daily"), dict):
            daily_norm: dict[str, dict[str, Any]] = {}
            for day_key, row in raw["daily"].items():
                if isinstance(row, dict):
                    daily_norm[str(day_key)] = self._normalize_counter_row(row)
            base["daily"] = daily_norm
        if isinstance(raw.get("by_model"), dict):
            base["by_model"] = self._cap_by_model(raw["by_model"])
        with self._lock:
            self._data = base

    def _snapshot_for_disk(self) -> dict[str, Any]:
        with self._lock:
            return {
                "totals": dict(self._data["totals"]),
                "daily": {k: dict(v) for k, v in self._data["daily"].items()},
                "by_model": {k: dict(v) for k, v in self._data["by_model"].items()},
            }

    def _write_disk(self, payload: dict[str, Any]) -> None:
        _atomic_write_json(self._path, payload, compact=True)

    def flush(self) -> None:
        """Immediately flush any pending usage.json changes to disk."""
        self._persister.flush()

    def record(self, *, kind: str, model: str, ok: bool, duration_s: float,
               images_count: int = 0, credits_est: float = 0.0) -> None:
        day = _today_str()
        now = int(time.time())
        with self._lock:
            tot = self._data["totals"]
            tot["requests"] += 1
            if ok:
                tot["ok"] += 1
                tot["duration_sum_s"] = round(tot["duration_sum_s"] + duration_s, 2)
                if kind == "work":
                    tot["work_images"] += max(1, images_count)
                    tot["work_req"] = int(tot.get("work_req") or 0) + 1
                    tot["credits_est"] = round(tot["credits_est"] + credits_est, 2)
                elif kind == "image":
                    tot["free_images"] += images_count
                    tot["free_req"] = int(tot.get("free_req") or 0) + 1
                elif kind == "chat":
                    tot["chat_turns"] += 1
            else:
                tot["errors"] += 1

            d_rec = self._data["daily"].setdefault(day, self._empty_day())
            d_rec["requests"] += 1
            if ok:
                d_rec["ok"] += 1
                d_rec["duration_sum_s"] = round(d_rec["duration_sum_s"] + duration_s, 2)
                if kind == "work":
                    d_rec["work_images"] += max(1, images_count)
                    d_rec["work_req"] = int(d_rec.get("work_req") or 0) + 1
                    d_rec["credits_est"] = round(d_rec["credits_est"] + credits_est, 2)
                elif kind == "image":
                    d_rec["free_images"] += images_count
                    d_rec["free_req"] = int(d_rec.get("free_req") or 0) + 1
                elif kind == "chat":
                    d_rec["chat_turns"] += 1
            else:
                d_rec["errors"] += 1

            # Prune daily records older than MAX_DAILY_DAYS
            if len(self._data["daily"]) > MAX_DAILY_DAYS:
                for old_key in sorted(self._data["daily"].keys())[:-MAX_DAILY_DAYS]:
                    self._data["daily"].pop(old_key, None)

            m_key = (model or "unknown").strip() or "unknown"
            by_model = self._data["by_model"]
            if m_key not in by_model and m_key != "other":
                non_other_cap = MAX_USAGE_MODELS - (0 if "other" in by_model else 1)
                if len(by_model) >= non_other_cap:
                    m_key = "other"

            m_rec = by_model.setdefault(
                m_key,
                self._empty_model(m_key, kind if m_key != "other" else "other"),
            )
            m_rec["requests"] += 1
            m_rec["last_used_at"] = now
            if ok:
                m_rec["ok"] += 1
                m_rec["images"] += images_count
                m_rec["credits_est"] = round(m_rec["credits_est"] + credits_est, 2)
                m_rec["duration_sum_s"] = round(m_rec["duration_sum_s"] + duration_s, 2)
            else:
                m_rec["errors"] += 1

        self._persister.mark_dirty()

    def summary(self, days: int = 14) -> dict[str, Any]:
        today_key = _today_str()
        now_dt = dt.date.today()
        with self._lock:
            totals = dict(self._data["totals"])
            today = dict(self._data["daily"].get(today_key) or self._empty_day())
            series = []
            for offset in range(days - 1, -1, -1):
                d = (now_dt - dt.timedelta(days=offset)).strftime("%Y-%m-%d")
                row = dict(self._data["daily"].get(d) or self._empty_day())
                row["date"] = d
                row["label"] = d[5:]
                series.append(row)
            models = []
            for m in self._data["by_model"].values():
                item = dict(m)
                item["avg_latency_s"] = (
                    round(item["duration_sum_s"] / item["ok"], 1) if item["ok"] else 0.0
                )
                models.append(item)

        models.sort(key=lambda x: x["requests"], reverse=True)
        ok_count = totals["ok"]
        req_count = totals["requests"]
        return {
            "today_date": today_key,
            "today": today,
            "totals": totals,
            "success_rate": round(ok_count * 100.0 / req_count, 1) if req_count else 100.0,
            "avg_latency_s": round(totals["duration_sum_s"] / ok_count, 1) if ok_count else 0.0,
            "daily_series": series,
            "models": models,
        }

    def reset(self) -> None:
        with self._lock:
            self._data = self._empty()
        self._persister.mark_dirty()
        self._persister.flush()


logs = LogHub()
cooldown = CooldownState()
requests_tracker = RequestTracker(cooldown_state=cooldown)
usage_store = UsageStore()
