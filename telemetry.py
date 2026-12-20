"""doubao2api — persistent logs, active request tracker, cooldown & usage stats."""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import threading
import time
from typing import Any

import app_config

MAX_MEM_LOGS = 1000
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_RECENT_REQUESTS = 150
MAX_DAILY_DAYS = 60
# Ascending cooldown ladder cap: even 8x of a long base never exceeds 1 hour.
COOLDOWN_MAX_SECONDS = 3600.0
# Concurrent tabs hitting risk control within this window count as one wave,
# not multiple consecutive escalations.
COOLDOWN_DEBOUNCE_SECONDS = 15.0


def _today_str(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")


def _time_str(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        app_config._atomic_replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class LogHub:
    """In-memory ring buffer + rotating file log, queryable by the UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._closed = False
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_MEM_LOGS)
        app_config.ensure_dirs()
        self._file_path = os.path.join(app_config.LOG_DIR, "doubao2api.log")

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
            self._write_file_locked(t_str, lvl, src, msg)
            self._cond.notify_all()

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

    def _write_file_locked(self, t_str: str, lvl: str, src: str, msg: str) -> None:
        try:
            if os.path.isfile(self._file_path) and os.path.getsize(self._file_path) > MAX_LOG_BYTES:
                bak = self._file_path + ".1"
                try:
                    if os.path.isfile(bak):
                        os.remove(bak)
                    os.replace(self._file_path, bak)
                except OSError:
                    pass
            with open(self._file_path, "a", encoding="utf-8") as f:
                f.write("%s [%s] [%s] %s\n" % (t_str, lvl, src, msg))
        except OSError:
            pass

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
            self._cond.notify_all()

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

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


class RequestTracker:
    """Tracks live requests, recent history, and upstream risk-control cooldown."""

    def __init__(self, data_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._recent: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_RECENT_REQUESTS)
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""
        self._cooldown_code: int | str | None = None
        self._cooldown_hits: int = 0
        self._consecutive_risk_hits: int = 0
        self._last_cooldown_trigger_at: float = 0.0
        self._free_quota_exhausted_date: str = ""
        self._free_quota_reason: str = ""
        self._free_quota_marked_at: int | None = None
        app_config.ensure_dirs()
        base_dir = data_dir or app_config.DATA_DIR
        self._recent_path = os.path.join(base_dir, "recent_requests.json")
        self._cooldown_path = os.path.join(base_dir, "cooldown_state.json")
        self._quota_path = os.path.join(base_dir, "quota_state.json")
        self._load_recent()
        self._load_cooldown()
        self._load_quota()

    def _load_recent(self) -> None:
        if not os.path.isfile(self._recent_path):
            return
        try:
            with open(self._recent_path, encoding="utf-8") as f:
                items = json.load(f)
            if isinstance(items, list):
                for item in items[-MAX_RECENT_REQUESTS:]:
                    if isinstance(item, dict):
                        self._recent.append(item)
        except (OSError, ValueError):
            pass

    def _save_recent_locked(self) -> None:
        try:
            _atomic_write_json(self._recent_path, list(self._recent))
        except OSError:
            pass

    # -- cooldown ----------------------------------------------------------

    def _load_cooldown(self) -> None:
        """Restore an unexpired cooldown so a restart does not reset the brake."""
        if not os.path.isfile(self._cooldown_path):
            return
        try:
            with open(self._cooldown_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        try:
            until = float(raw.get("cooldown_until") or 0.0)
            hits = int(raw.get("cooldown_hits") or 0)
            consec = int(raw.get("consecutive_risk_hits") or 0)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._cooldown_until = until
            self._cooldown_hits = max(0, hits)
            self._consecutive_risk_hits = max(0, consec)
            self._cooldown_reason = str(raw.get("cooldown_reason") or "")
            code = raw.get("cooldown_code")
            self._cooldown_code = code
        if until <= time.time():
            # Expired while the app was down: keep the counters, drop the window.
            with self._lock:
                self._cooldown_until = 0.0
                self._cooldown_reason = ""
                self._cooldown_code = None
                self._save_cooldown_locked()

    def _save_cooldown_locked(self) -> None:
        payload = {
            "cooldown_until": self._cooldown_until,
            "cooldown_reason": self._cooldown_reason,
            "cooldown_code": self._cooldown_code,
            "cooldown_hits": self._cooldown_hits,
            "consecutive_risk_hits": self._consecutive_risk_hits,
            "saved_at": int(time.time()),
        }
        try:
            _atomic_write_json(self._cooldown_path, payload)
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

    def trigger_cooldown(self, seconds: float, reason: str,
                         code: int | str | None = None,
                         escalate: bool = True) -> float:
        """Open (or extend) the cooldown gate. Returns the effective seconds.

        Multiple concurrent tabs tripping risk control within
        COOLDOWN_DEBOUNCE_SECONDS count as a single wave so the ladder does not
        immediately jump from 1x to 8x on one parallel batch.
        """
        if seconds <= 0:
            return 0.0
        now = time.time()
        with self._lock:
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
                hits = max(1, self._consecutive_risk_hits)
                effective = self._escalate(seconds, hits)
            else:
                effective = min(float(COOLDOWN_MAX_SECONDS), float(seconds))
            self._cooldown_until = max(self._cooldown_until, now + effective)
            self._cooldown_reason = reason
            self._cooldown_code = code
            self._save_cooldown_locked()
            return float(effective)

    def clear_cooldown(self) -> None:
        with self._lock:
            self._cooldown_until = 0.0
            self._cooldown_reason = ""
            self._cooldown_code = None
            self._consecutive_risk_hits = 0
            self._last_cooldown_trigger_at = 0.0
            self._save_cooldown_locked()

    # -- daily free image quota tracking -----------------------------------

    def _load_quota(self) -> None:
        if not os.path.isfile(self._quota_path):
            return
        try:
            with open(self._quota_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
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
            _atomic_write_json(self._quota_path, payload)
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

    def cooldown_status(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            rem = max(0.0, self._cooldown_until - now)
            active = rem > 0.2
            return {
                "active": active,
                "remaining_s": round(rem, 1) if active else 0,
                "until": int(self._cooldown_until) if active else None,
                "reason": self._cooldown_reason if active else "",
                "code": self._cooldown_code if active else None,
                "total_hits": self._cooldown_hits,
                "consecutive_hits": self._consecutive_risk_hits,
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
                "prompt_full": raw_prompt[:2000],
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
            rec = {
                "id": req_id,
                "kind": kind if kind is not None else base["kind"],
                "model": model if model is not None else base["model"],
                "backend": backend if backend is not None else base["backend"],
                "ratio": base["ratio"],
                "prompt_preview": base["prompt_preview"],
                "prompt_full": base.get("prompt_full") or base["prompt_preview"],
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
            self._save_recent_locked()
            if status == "ok" and self._consecutive_risk_hits:
                # Any clean turn proves the account is healthy again: reset the
                # ladder so the next risk hit starts back at 1x.
                self._consecutive_risk_hits = 0
                self._save_cooldown_locked()
            return rec

    def snapshot(self, limit_recent: int = 60) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            active = []
            for item in self._active.values():
                d = dict(item)
                d["elapsed_s"] = round(now - item["started_at"], 1)
                active.append(d)
            recent = list(self._recent)[-limit_recent:]
        recent.reverse()
        return {
            "cooldown": self.cooldown_status(),
            "free_quota": self.free_quota_status(),
            "active": active,
            "recent": recent,
        }

    def clear_recent(self) -> None:
        with self._lock:
            self._recent.clear()
            self._save_recent_locked()


class UsageStore:
    """Persists daily and per-model usage metrics in data/usage.json."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        app_config.ensure_dirs()
        self._path = os.path.join(app_config.DATA_DIR, "usage.json")
        self._data = self._empty()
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
            "chat_turns": 0,
            "credits_est": 0.0,
            "duration_sum_s": 0.0,
        }

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                base = self._empty()
                base["totals"].update(raw.get("totals") or {})
                if isinstance(raw.get("daily"), dict):
                    base["daily"] = raw["daily"]
                if isinstance(raw.get("by_model"), dict):
                    base["by_model"] = raw["by_model"]
                self._data = base
        except (OSError, ValueError):
            pass

    def _save_locked(self) -> None:
        try:
            _atomic_write_json(self._path, self._data)
        except OSError:
            pass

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
                    tot["credits_est"] = round(tot["credits_est"] + credits_est, 2)
                elif kind == "image":
                    tot["free_images"] += images_count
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
                    d_rec["credits_est"] = round(d_rec["credits_est"] + credits_est, 2)
                elif kind == "image":
                    d_rec["free_images"] += images_count
                elif kind == "chat":
                    d_rec["chat_turns"] += 1
            else:
                d_rec["errors"] += 1

            # Prune daily records older than MAX_DAILY_DAYS
            if len(self._data["daily"]) > MAX_DAILY_DAYS:
                for old_key in sorted(self._data["daily"].keys())[:-MAX_DAILY_DAYS]:
                    self._data["daily"].pop(old_key, None)

            m_key = model or "unknown"
            m_rec = self._data["by_model"].setdefault(m_key, {
                "model": m_key,
                "kind": kind,
                "requests": 0,
                "ok": 0,
                "errors": 0,
                "images": 0,
                "credits_est": 0.0,
                "duration_sum_s": 0.0,
                "last_used_at": None,
            })
            m_rec["requests"] += 1
            m_rec["last_used_at"] = now
            if ok:
                m_rec["ok"] += 1
                m_rec["images"] += images_count
                m_rec["credits_est"] = round(m_rec["credits_est"] + credits_est, 2)
                m_rec["duration_sum_s"] = round(m_rec["duration_sum_s"] + duration_s, 2)
            else:
                m_rec["errors"] += 1

            self._save_locked()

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
            self._save_locked()


logs = LogHub()
requests_tracker = RequestTracker()
usage_store = UsageStore()
