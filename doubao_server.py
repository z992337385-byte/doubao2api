"""doubao2api — OpenAI-compatible proxy + Web/Desktop management server.

OpenAI Endpoints
    POST /v1/images/generations   Seedream & Work-mode image generation
    POST /v1/chat/completions     Chat completions (real SSE streaming + keepalive)
    GET  /v1/models               Enabled model list
    GET  /healthz                 Service & worker health

Management Console
    GET  /                        Web / pywebview console UI
    *    /api/admin/*             Console management APIs
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import uuid
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import app_config
from doubao_session import extract_session, parse_import, session_info
from doubao_worker import WORK_EFFORT_LEVELS, DoubaoError, DoubaoWorker
from telemetry import logs, requests_tracker, usage_store

HERE = app_config.HERE

# Canonical model catalog shown in the UI, with backwards-compatible aliases.
MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "seedream-5.5",
        "backend": "Seedream 5.5",
        "kind": "image",
        "billing": "free_quota",
        "description": "最新一代旗舰生图模型，细节与光影表现最佳",
        "aliases": ["doubao-seedream-5.5"],
    },
    {
        "id": "seedream-5.0-pro",
        "backend": "Seedream 5.0 Pro",
        "kind": "image",
        "billing": "free_quota",
        "description": "高画质专业版，构图与质感均衡",
        "aliases": ["doubao-seedream-5.0-pro"],
    },
    {
        "id": "seedream-5.0-flash",
        "backend": "Seedream 5.0 Flash",
        "kind": "image",
        "billing": "free_quota",
        "description": "快速生图版本，响应更快",
        "aliases": ["seedream-5.0", "doubao-seedream-5.0", "doubao-seedream-5.0-flash", "doubao-image"],
    },
    {
        "id": "seedream-4.5",
        "backend": "Seedream 4.5",
        "kind": "image",
        "billing": "free_quota",
        "description": "稳定经典版本，风格兼容性好",
        "aliases": ["doubao-seedream-4.5"],
    },
    {
        "id": "seedream-4.0",
        "backend": "Seedream 4.0",
        "kind": "image",
        "billing": "free_quota",
        "description": "轻量生图版本",
        "aliases": ["doubao-seedream-4.0"],
    },
    {
        "id": "work",
        "backend": "work-agent",
        "kind": "work",
        "billing": "credits",
        "description": "工作模式智能体生图（消耗账号积分，不受每日免费生图次数限制）",
        "aliases": ["doubao-work", "seedream-work", "credit"],
    },
    {
        "id": "doubao",
        "backend": "Doubao",
        "kind": "chat",
        "billing": "free",
        "description": "豆包标准对话模型，支持日常问答与意图识图",
        "aliases": [],
    },
    {
        "id": "doubao-pro",
        "backend": "Doubao Pro",
        "kind": "chat",
        "billing": "free",
        "description": "豆包增强对话模型",
        "aliases": [],
    },
    {
        "id": "doubao-2.1-pro",
        "backend": "Doubao 2.1 Pro",
        "kind": "chat",
        "billing": "free",
        "description": "豆包 2.1 Pro 对话模型",
        "aliases": [],
    },
]

IMAGE_MODELS: dict[str, str] = {}
TEXT_MODELS: dict[str, str] = {}
WORK_MODE_ALIASES: set[str] = set()
ALIAS_TO_CANONICAL: dict[str, str] = {}

for _entry in MODEL_CATALOG:
    _cid = _entry["id"]
    _all_ids = [_cid] + list(_entry.get("aliases") or [])
    for _mid in _all_ids:
        ALIAS_TO_CANONICAL[_mid] = _cid
        if _entry["kind"] == "image":
            IMAGE_MODELS[_mid] = _entry["backend"]
        elif _entry["kind"] == "work":
            WORK_MODE_ALIASES.add(_mid)
        elif _entry["kind"] == "chat":
            TEXT_MODELS[_mid] = _entry["backend"]

_RATIO_TABLE = [
    ((1, 1), "1:1"),
    ((4, 3), "4:3"), ((3, 4), "3:4"),
    ((3, 2), "3:2"), ((2, 3), "2:3"),
    ((16, 9), "16:9"), ((9, 16), "9:16"),
    ((21, 9), "21:9"), ((9, 21), "9:21"),
]

IMAGE_SHORT_WAIT = 18.0
CHAT_SHORT_WAIT = 15.0
KEEPALIVE_SECONDS = 10.0


def size_to_ratio(size: str | None) -> str:
    """Turn '1536x1024' or '16:9' into a ratio Doubao understands."""
    raw = (size or "").strip().lower()
    if not raw or raw == "auto":
        return "auto"
    if ":" in raw:
        return raw
    m = re.match(r"^(\d+)\s*[x×*]\s*(\d+)$", raw)
    if not m:
        return "auto"
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return "auto"
    target = w / h
    best, best_err = "auto", 0.06
    for (rw, rh), label in _RATIO_TABLE:
        err = abs(target - rw / rh)
        if err < best_err:
            best, best_err = label, err
    return best


app = FastAPI(title="Doubao2API", version=app_config.VERSION)

os.makedirs(app_config.STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=app_config.STATIC_DIR), name="static")

_state: dict[str, Any] = {
    "worker": None,
    "session": None,
    "session_path": app_config.SESSION_PATH,
    "listen_host": "127.0.0.1",
    "listen_port": 2077,
    "server_started_at": int(time.time()),
    "boot_error": None,
    "worker_op": None,   # starting | stopping | restarting | refreshing
    "show_window_cb": None,
}
_worker_op_lock = threading.Lock()


def set_show_window_callback(cb) -> None:
    _state["show_window_cb"] = cb


# --------------------------------------------------------------------------
# session & worker management


def _worker_log(msg: str) -> None:
    low = msg.lower()
    if any(w in low for w in ("异常", "失败", "crash", "error")):
        logs.warn("worker", msg)
    else:
        logs.info("worker", msg)


def load_or_extract_session(path: str | None = None,
                            force_refresh: bool = False) -> dict | None:
    target = path or _state.get("session_path") or app_config.SESSION_PATH
    if not force_refresh and target and os.path.isfile(target):
        try:
            with open(target, encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("host_cookies"):
                return cached
        except (OSError, ValueError) as exc:
            logs.warn("session", "读取缓存登录态失败，将尝试重新提取: %s" % exc)

    try:
        sess = extract_session()
    except Exception as exc:
        logs.warn("session", "未能从豆包桌面客户端提取登录态: %s" % exc)
        return None

    if not sess.get("host_cookies"):
        logs.warn("session", "豆包桌面客户端中未找到登录 Cookie，请先登录客户端")
        return None

    save_session_file(sess, target)
    logs.info("session", "已从豆包桌面客户端提取并保存 %d 条 Cookie" % len(sess["host_cookies"]))
    return sess


def save_session_file(session: dict, path: str | None = None) -> None:
    target = path or _state.get("session_path") or app_config.SESSION_PATH
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(session, f, ensure_ascii=False, indent=1)
    os.replace(tmp, target)


def start_worker_async(*, session: dict | None = None,
                       headless_override: bool | None = None) -> None:
    def _task() -> None:
        with _worker_op_lock:
            _state["worker_op"] = "starting"
            try:
                existing: DoubaoWorker | None = _state.get("worker")
                if existing and existing._thread and existing._thread.is_alive():
                    return
                sess = session or _state.get("session")
                if not sess:
                    sess = load_or_extract_session(_state.get("session_path"))
                    _state["session"] = sess
                if not sess or not sess.get("host_cookies"):
                    _state["boot_error"] = "未检测到豆包登录态，请在“账户”页面提取或粘贴导入 Cookie"
                    logs.warn("server", _state["boot_error"])
                    return

                cfg = app_config.load()
                headless = cfg["headless"] if headless_override is None else headless_override
                worker = DoubaoWorker(
                    sess,
                    headless=headless,
                    log=_worker_log,
                    pages=cfg["pages"],
                    transport=cfg["transport"],
                    auto_restart=cfg["auto_restart"],
                    reuse_conversation=cfg["reuse_conversation"],
                    reuse_max_turns=cfg["reuse_max_turns"],
                    user_data_dir=app_config.BROWSER_PROFILE_DIR,
                )
                _state["worker"] = worker
                _state["boot_error"] = None
                worker.start(wait=False)
            except Exception as exc:  # noqa: BLE001
                _state["boot_error"] = str(exc)
                logs.error("server", "启动浏览器工作线程失败: %s" % exc)
            finally:
                _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-starter", daemon=True).start()


def stop_worker_async() -> None:
    def _task() -> None:
        with _worker_op_lock:
            _state["worker_op"] = "stopping"
            try:
                worker: DoubaoWorker | None = _state.get("worker")
                if worker is not None:
                    logs.info("server", "正在停止浏览器工作服务…")
                    worker.stop()
                    logs.info("server", "浏览器工作服务已停止")
            except Exception as exc:  # noqa: BLE001
                logs.error("server", "停止工作服务异常: %s" % exc)
            finally:
                _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-stopper", daemon=True).start()


def restart_worker_async(session: dict | None = None) -> None:
    def _task() -> None:
        with _worker_op_lock:
            _state["worker_op"] = "restarting"
            try:
                worker: DoubaoWorker | None = _state.get("worker")
                if worker is not None:
                    logs.info("server", "正在重启浏览器以应用最新状态…")
                    worker.stop()
                sess = session or _state.get("session")
                if not sess:
                    sess = load_or_extract_session(_state.get("session_path"))
                    _state["session"] = sess
                if not sess or not sess.get("host_cookies"):
                    _state["boot_error"] = "未检测到豆包登录态，无法启动浏览器"
                    logs.warn("server", _state["boot_error"])
                    return
                cfg = app_config.load()
                new_worker = DoubaoWorker(
                    sess,
                    headless=cfg["headless"],
                    log=_worker_log,
                    pages=cfg["pages"],
                    transport=cfg["transport"],
                    auto_restart=cfg["auto_restart"],
                    reuse_conversation=cfg["reuse_conversation"],
                    reuse_max_turns=cfg["reuse_max_turns"],
                    user_data_dir=app_config.BROWSER_PROFILE_DIR,
                )
                _state["worker"] = new_worker
                _state["boot_error"] = None
                new_worker.start(wait=False)
            except Exception as exc:  # noqa: BLE001
                _state["boot_error"] = str(exc)
                logs.error("server", "重启工作服务失败: %s" % exc)
            finally:
                _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-restarter", daemon=True).start()


# --------------------------------------------------------------------------
# request guards & helpers


def check_api_key(request: Request) -> None:
    expected = (app_config.load().get("api_key") or "").strip()
    if not expected:
        return
    auth = (request.headers.get("authorization") or "").strip()
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif request.headers.get("x-api-key"):
        token = request.headers["x-api-key"].strip()
    if token != expected:
        raise HTTPException(status_code=401, detail="API Key 校验未通过，请检查 Authorization 请求头")


def check_model_enabled(model_id: str) -> str:
    canonical = ALIAS_TO_CANONICAL.get(model_id, model_id)
    disabled = set(app_config.load().get("disabled_models") or [])
    if model_id in disabled or canonical in disabled:
        raise HTTPException(
            status_code=403,
            detail="模型 %r 已在“模型目录”中停用，开启后即可调用" % model_id)
    return canonical


def check_cooldown() -> None:
    cd = requests_tracker.cooldown_status()
    if cd["active"]:
        raise HTTPException(
            status_code=429,
            detail="触发豆包风控保护冷却中（剩余 %.0f 秒）：%s。可在控制台“冷却与请求”页手动解除。"
                   % (cd["remaining_s"], cd["reason"] or "请求过于频繁"),
            headers={"Retry-After": str(max(1, int(cd["remaining_s"])))},
        )


def get_ready_worker() -> DoubaoWorker:
    worker: DoubaoWorker | None = _state.get("worker")
    if worker is None or worker.state == "stopped":
        detail = _state.get("boot_error") or "工作服务当前未启动，请在控制台左下角点击“启动服务”"
        raise HTTPException(status_code=503, detail=detail)
    if worker.state == "starting" or not worker.is_ready:
        if worker.state == "crashed" and worker.last_error:
            raise HTTPException(status_code=503,
                                detail="浏览器异常退出: %s" % worker.last_error)
        elapsed = time.time() - (worker.started_at or time.time())
        raise HTTPException(
            status_code=503,
            detail="STARTING: 浏览器仍在启动预热中（已用 %.0f 秒，通常需 35~75 秒），"
                   "本次未提交请求、未消耗额度，请稍后重试。" % elapsed)
    return worker


def download_image(client: httpx.Client, url: str) -> bytes:
    resp = client.get(url, timeout=120)
    resp.raise_for_status()
    return resp.content


class ImageRequest(BaseModel):
    prompt: str = Field(..., description="image prompt")
    model: str | None = None
    n: int = 1
    size: str | None = None
    response_format: str = "b64_json"
    user: str | None = None
    reasoning_effort: str | None = Field(
        default=None, description="work mode reasoning effort: low|medium|high|extra_high|max")


class ChatMessage(BaseModel):
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model: str = "doubao"
    messages: list[ChatMessage]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None


def _msg_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(
            c.get("text", "") for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        ).strip()
    return ""


def messages_to_prompt(messages: list[ChatMessage]) -> str:
    """Format OpenAI messages cleanly while keeping single-turn prompts verbatim."""
    cleaned: list[tuple[str, str]] = []
    for m in messages:
        text = _msg_text(m.content)
        if text:
            cleaned.append(((m.role or "user").lower(), text))
    if not cleaned:
        return ""
    if len(cleaned) == 1 and cleaned[0][0] == "user":
        return cleaned[0][1]

    sys_parts = [t for r, t in cleaned if r in ("system", "developer")]
    dialog = [(r, t) for r, t in cleaned if r not in ("system", "developer")]
    if not dialog:
        return "\n\n".join(sys_parts)
    if len(dialog) == 1 and dialog[0][0] == "user" and len(sys_parts) == 1:
        return "[系统要求]\n%s\n\n%s" % (sys_parts[0], dialog[0][1])

    out = []
    if sys_parts:
        out.append("[系统要求]\n" + "\n".join(sys_parts))
    role_map = {"user": "用户", "assistant": "助手", "tool": "工具"}
    lines = ["%s：%s" % (role_map.get(r, r), t) for r, t in dialog]
    out.append("[对话上下文]\n" + "\n\n".join(lines))
    out.append("请直接给出助手针对最后一轮的回复：")
    return "\n\n".join(out)


def _run_with_keepalive(build_fn, short_wait: float):
    """Run build_fn on a thread; return JSON directly if fast, else whitespace-keepalive stream."""
    box: dict[str, Any] = {}

    def _runner():
        try:
            box["payload"] = build_fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        except BaseException as exc:
            box["error"] = RuntimeError("interrupted: %s" % type(exc).__name__)

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(short_wait)

    if not t.is_alive():
        exc = box.get("error")
        if exc is None:
            return JSONResponse(box["payload"])
        raise exc

    def _stream():
        while t.is_alive():
            yield " "
            t.join(KEEPALIVE_SECONDS)
        exc = box.get("error")
        if exc is None:
            yield json.dumps(box["payload"], ensure_ascii=False)
            return
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        yield json.dumps({"error": {"message": detail, "type": "service_error"},
                          "data": []}, ensure_ascii=False)

    return StreamingResponse(_stream(), media_type="application/json")


# --------------------------------------------------------------------------
# OpenAI-compatible routes


@app.get("/healthz")
def healthz():
    worker: DoubaoWorker | None = _state.get("worker")
    snap = worker.status_snapshot() if worker else {"state": "stopped", "ready": False}
    ready = bool(snap.get("ready"))
    totals = usage_store.summary(days=1)["totals"]
    payload = {
        "status": "ok" if ready else snap.get("state", "stopped"),
        "ready": ready,
        "version": app_config.VERSION,
        "uptime_s": int(time.time() - _state["server_started_at"]),
        "started_at": _state["server_started_at"],
        "requests": totals["requests"],
        "errors": totals["errors"],
        "worker": snap,
        "worker_error": snap.get("last_error") or _state.get("boot_error"),
        "cooldown": requests_tracker.cooldown_status(),
    }
    if not ready:
        payload["hint"] = "请等待 ready=true 后再发送请求（冷启动通常需要 35~75 秒）"
    return payload


@app.get("/v1/models")
def list_models(request: Request):
    check_api_key(request)
    now = int(time.time())
    disabled = set(app_config.load().get("disabled_models") or [])
    data = []
    for entry in MODEL_CATALOG:
        if entry["id"] in disabled:
            continue
        all_ids = [entry["id"]] + list(entry.get("aliases") or [])
        for mid in all_ids:
            if mid in disabled:
                continue
            caps: dict[str, Any] = {}
            if entry["kind"] in ("image", "work"):
                caps["image_generation"] = True
            if entry["kind"] == "work":
                caps["billed_by"] = "credits"
            if entry["kind"] == "chat":
                caps["chat"] = True
            data.append({
                "id": mid,
                "object": "model",
                "created": now,
                "owned_by": "bytedance",
                "name": entry["description"] if entry["kind"] == "work" else entry["backend"],
                "capabilities": caps,
            })
    return {"object": "list", "data": data}


@app.post("/v1/images/generations")
def images_generations(req: ImageRequest, request: Request):
    check_api_key(request)
    check_cooldown()
    cfg = app_config.load()
    model_name = (req.model or cfg["default_image_model"] or "seedream-5.5").strip()
    canonical = check_model_enabled(model_name)

    backend = IMAGE_MODELS.get(model_name)
    use_work = model_name in WORK_MODE_ALIASES
    if backend is None and not use_work:
        raise HTTPException(
            status_code=400,
            detail="未知生图模型 %r；可选模型: %s"
                   % (model_name, ", ".join(sorted(IMAGE_MODELS | WORK_MODE_ALIASES))))

    effort = None
    if use_work:
        eff_name = (req.reasoning_effort or cfg["default_reasoning_effort"] or "low").lower()
        effort = WORK_EFFORT_LEVELS.get(eff_name)
        if effort is None:
            raise HTTPException(
                status_code=400,
                detail="未知 reasoning_effort %r；可选: %s"
                       % (req.reasoning_effort, ", ".join(sorted(WORK_EFFORT_LEVELS))))

    worker = get_ready_worker()
    forced_ratio = (cfg.get("force_image_ratio") or "").strip()
    ratio = forced_ratio if forced_ratio else size_to_ratio(req.size)
    req_id = uuid.uuid4().hex[:10]
    kind = "work" if use_work else "image"

    requests_tracker.start(
        req_id=req_id,
        kind=kind,
        model=canonical,
        backend=backend or "work-agent",
        ratio=ratio,
        prompt=req.prompt,
    )
    logs.info("request", "[#%s] 开始生图 model=%s ratio=%s prompt=%s"
              % (req_id, model_name, ratio, " ".join(req.prompt.split())[:50]))

    def build() -> dict:
        transport_used = ""
        try:
            if use_work:
                result = worker.complete(
                    req.prompt,
                    timeout=float(cfg["image_timeout"]),
                    ratio=ratio,
                    ratio_forced=bool(forced_ratio),
                    work=True,
                    reasoning_effort=effort,
                    n=max(1, req.n),
                    request_id=req_id,
                )
            else:
                result = worker.complete(
                    req.prompt,
                    timeout=float(cfg["image_timeout"]),
                    image_model=backend,
                    ratio=ratio,
                    ratio_forced=bool(forced_ratio),
                    n=max(1, req.n),
                    request_id=req_id,
                )
            transport_used = result.get("transport") or ""
        except DoubaoError as exc:
            msg = str(exc)
            fail_transport = exc.transport or transport_used
            if exc.risk_control:
                actual_cd = requests_tracker.trigger_cooldown(cfg["cooldown_seconds"], msg,
                                                              code=exc.code)
                logs.warn("request", "[#%s] 触发豆包风控，已进入 %.0fs 冷却 (通道=%s): %s"
                          % (req_id, actual_cd, fail_transport or "-", msg))
                rec = requests_tracker.finish(req_id, status="rate_limited", http_status=429,
                                              transport=fail_transport, error=msg)
                usage_store.record(kind=kind, model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                raise HTTPException(status_code=429, detail=msg) from exc

            code_http = 504 if "TIMEOUT_MAY_HAVE_IMAGE" in msg else 502
            logs.error("request", "[#%s] 生图失败: %s" % (req_id, msg))
            rec = requests_tracker.finish(req_id, status="error", http_status=code_http,
                                          transport=fail_transport, error=msg)
            usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
            raise HTTPException(status_code=code_http, detail=msg) from exc

        upstream_total = len(result["images"])
        images = result["images"][: max(1, req.n)]
        if upstream_total > len(images):
            logs.warn(
                "request",
                "[#%s] 注意：豆包上游本次实际生成了 %d 张图，已按 n=%d 截断返回（多出的 %d 张已消耗上游额度）"
                % (req_id, upstream_total, len(images), upstream_total - len(images)),
            )
        if not images:
            reply = (result.get("text") or "").strip()
            if any(w in reply for w in ("额度", "订阅", "quota", "limit")):
                err_msg = "豆包账号今日免费生图额度已用完（可改用 model=\"work\" 积分模式）: %s" % (reply[:200] or "无详情")
                logs.warn("request", "[#%s] %s" % (req_id, err_msg))
                rec = requests_tracker.finish(req_id, status="rate_limited", http_status=429,
                                              transport=transport_used, error=err_msg)
                usage_store.record(kind=kind, model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                raise HTTPException(status_code=429, detail=err_msg)
            err_msg = "豆包未返回图片（可能被当成普通对话），回复内容: %s" % (reply[:260] or "(空)")
            logs.warn("request", "[#%s] %s" % (req_id, err_msg))
            rec = requests_tracker.finish(req_id, status="error", http_status=502,
                                          transport=transport_used, error=err_msg)
            usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
            raise HTTPException(status_code=502, detail=err_msg)

        data = []
        if req.response_format == "url":
            for img in images:
                data.append({"url": img["url"], "revised_prompt": req.prompt})
        else:
            with httpx.Client(follow_redirects=True) as client:
                for img in images:
                    try:
                        raw = download_image(client, img["url"])
                    except Exception as exc:
                        err_msg = "下载生成图片失败: %s" % exc
                        logs.error("request", "[#%s] %s" % (req_id, err_msg))
                        rec = requests_tracker.finish(req_id, status="error", http_status=502,
                                                      transport=transport_used, error=err_msg)
                        usage_store.record(kind=kind, model=canonical, ok=False,
                                           duration_s=rec["duration_s"])
                        raise HTTPException(status_code=502, detail=err_msg) from exc
                    data.append({"b64_json": base64.b64encode(raw).decode("ascii"),
                                 "revised_prompt": req.prompt})

        credits = float(cfg["work_credit_per_image"]) if use_work else 0.0
        rec = requests_tracker.finish(
            req_id,
            status="ok",
            http_status=200,
            transport=transport_used,
            images_count=len(data),
            credits_est=credits,
        )
        usage_store.record(
            kind=kind,
            model=canonical,
            ok=True,
            duration_s=rec["duration_s"],
            images_count=len(data),
            credits_est=credits,
        )
        dims = ", ".join(
            "%sx%s" % (img.get("width") or "?", img.get("height") or "?")
            for img in images
        )
        logs.info("request", "[#%s] 生图完成 (%d 张, %.1fs, 通道=%s, 尺寸=%s)"
                  % (req_id, len(data), rec["duration_s"], transport_used or "-", dims or "-"))
        return {"created": int(time.time()), "data": data,
                "model": model_name, "backend": backend or "work-agent"}

    return _run_with_keepalive(build, IMAGE_SHORT_WAIT)


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest, request: Request):
    check_api_key(request)
    check_cooldown()
    canonical = check_model_enabled(req.model or "doubao")
    worker = get_ready_worker()
    prompt = messages_to_prompt(req.messages)
    if not prompt:
        raise HTTPException(status_code=400, detail="messages 中没有可用的文本内容")

    cfg = app_config.load()
    req_id = uuid.uuid4().hex[:10]
    requests_tracker.start(
        req_id=req_id,
        kind="chat",
        model=canonical,
        backend=TEXT_MODELS.get(req.model, "Doubao"),
        prompt=prompt,
    )
    logs.info("request", "[#%s] 开始对话 model=%s stream=%s" % (req_id, req.model, req.stream))

    if req.stream:
        return _stream_chat_completion(worker, req, canonical, prompt, req_id, cfg)

    def build() -> dict:
        try:
            result = worker.complete(prompt, timeout=float(cfg["chat_timeout"]),
                                     request_id=req_id)
        except DoubaoError as exc:
            msg = str(exc)
            fail_transport = exc.transport
            if exc.risk_control:
                actual_cd = requests_tracker.trigger_cooldown(cfg["cooldown_seconds"], msg,
                                                              code=exc.code)
                logs.warn("request", "[#%s] 触发豆包风控，已进入 %.0fs 冷却 (通道=%s): %s"
                          % (req_id, actual_cd, fail_transport or "-", msg))
                rec = requests_tracker.finish(req_id, status="rate_limited",
                                              http_status=429,
                                              transport=fail_transport, error=msg)
                usage_store.record(kind="chat", model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                raise HTTPException(status_code=429, detail=msg) from exc
            rec = requests_tracker.finish(req_id, status="error", http_status=502,
                                          transport=fail_transport, error=msg)
            usage_store.record(kind="chat", model=canonical, ok=False,
                               duration_s=rec["duration_s"])
            logs.error("request", "[#%s] 对话失败: %s" % (req_id, msg))
            raise HTTPException(status_code=502, detail=msg) from exc

        text = result.get("text") or ""
        images = result.get("images") or []
        transport_used = result.get("transport") or ""
        content: Any = text
        if images:
            content = [{"type": "text", "text": text}] if text else []
            for img in images:
                content.append({"type": "image_url", "image_url": {"url": img["url"]}})

        rec = requests_tracker.finish(
            req_id, status="ok", http_status=200,
            transport=transport_used, images_count=len(images),
        )
        usage_store.record(kind="chat", model=canonical, ok=True,
                           duration_s=rec["duration_s"], images_count=len(images))
        logs.info("request", "[#%s] 对话完成 (%.1fs, 通道=%s)"
                  % (req_id, rec["duration_s"], transport_used or "-"))

        created = int(time.time())
        return {
            "id": "chatcmpl-" + req_id,
            "object": "chat.completion",
            "created": created,
            "model": req.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    return _run_with_keepalive(build, CHAT_SHORT_WAIT)


def _stream_chat_completion(worker: DoubaoWorker, req: ChatRequest, canonical: str,
                            prompt: str, req_id: str, cfg: dict) -> StreamingResponse:
    q: queue.Queue[tuple[str, Any]] = queue.Queue()
    emitted_any = {"flag": False}

    def on_delta(piece: str) -> None:
        emitted_any["flag"] = True
        q.put(("delta", piece))

    def runner() -> None:
        try:
            res = worker.complete(prompt, timeout=float(cfg["chat_timeout"]),
                                  on_delta=on_delta, request_id=req_id)
            q.put(("done", res))
        except Exception as exc:  # noqa: BLE001
            q.put(("error", exc))

    threading.Thread(target=runner, daemon=True).start()

    def sse():
        created = int(time.time())
        cid = "chatcmpl-" + req_id
        # Initial role chunk
        first = {
            "id": cid, "object": "chat.completion.chunk", "created": created,
            "model": req.model,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        yield "data: %s\n\n" % json.dumps(first, ensure_ascii=False)

        while True:
            try:
                kind, payload = q.get(timeout=KEEPALIVE_SECONDS)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue

            if kind == "delta":
                chunk = {
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {"content": payload}, "finish_reason": None}],
                }
                yield "data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)
            elif kind == "done":
                result = payload
                transport_used = result.get("transport") or ""
                text = result.get("text") or ""
                images = result.get("images") or []
                if not emitted_any["flag"] and text:
                    chunk = {
                        "id": cid, "object": "chat.completion.chunk", "created": created,
                        "model": req.model,
                        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                    }
                    yield "data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)
                if images:
                    md_imgs = "\n" + "\n".join("![](%s)" % img["url"] for img in images)
                    chunk = {
                        "id": cid, "object": "chat.completion.chunk", "created": created,
                        "model": req.model,
                        "choices": [{"index": 0, "delta": {"content": md_imgs}, "finish_reason": None}],
                    }
                    yield "data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)

                end_chunk = {
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield "data: %s\n\n" % json.dumps(end_chunk, ensure_ascii=False)
                yield "data: [DONE]\n\n"
                rec = requests_tracker.finish(
                    req_id, status="ok", http_status=200,
                    transport=transport_used, images_count=len(images),
                )
                usage_store.record(kind="chat", model=canonical, ok=True,
                                   duration_s=rec["duration_s"], images_count=len(images))
                logs.info("request", "[#%s] 流式对话完成 (%.1fs)" % (req_id, rec["duration_s"]))
                break
            elif kind == "error":
                exc = payload
                msg = str(exc)
                fail_transport = ""
                if isinstance(exc, DoubaoError):
                    fail_transport = exc.transport
                if isinstance(exc, DoubaoError) and exc.risk_control:
                    actual_cd = requests_tracker.trigger_cooldown(cfg["cooldown_seconds"], msg,
                                                                  code=exc.code)
                    logs.warn("request", "[#%s] 流式对话触发风控，已进入 %.0fs 冷却 (通道=%s): %s"
                              % (req_id, actual_cd, fail_transport or "-", msg))
                    rec = requests_tracker.finish(req_id, status="rate_limited",
                                                  http_status=429,
                                                  transport=fail_transport, error=msg)
                else:
                    rec = requests_tracker.finish(req_id, status="error",
                                                  http_status=502,
                                                  transport=fail_transport, error=msg)
                usage_store.record(kind="chat", model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                logs.error("request", "[#%s] 流式对话失败: %s" % (req_id, msg))
                err_ev = {"error": {"message": msg, "type": "upstream_error"}}
                yield "data: %s\n\n" % json.dumps(err_ev, ensure_ascii=False)
                yield "data: [DONE]\n\n"
                break

    return StreamingResponse(sse(), media_type="text/event-stream")


@app.exception_handler(DoubaoError)
def doubao_error_handler(_request: Request, exc: DoubaoError):
    return JSONResponse(status_code=502, content={"error": {"message": str(exc)}})


# --------------------------------------------------------------------------
# Admin Console Routes (/api/admin/*)


def _listen_info() -> dict[str, Any]:
    host = _state["listen_host"]
    port = _state["listen_port"]
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return {
        "host": host,
        "port": port,
        "base_url": "http://%s:%d" % (connect_host, port),
        "v1_url": "http://%s:%d/v1" % (connect_host, port),
    }


@app.get("/")
def index_page():
    html_path = os.path.join(app_config.STATIC_DIR, "index.html")
    if os.path.isfile(html_path):
        return FileResponse(html_path, headers={"Cache-Control": "no-cache"})
    return HTMLResponse("<h3>Doubao2API 服务正在运行，未找到 static/index.html</h3>")


@app.get("/api/admin/overview")
def admin_overview():
    worker: DoubaoWorker | None = _state.get("worker")
    w_snap = worker.status_snapshot() if worker else {
        "state": "stopped", "ready": False, "tabs_open": 0,
        "tabs_target": app_config.get("pages"), "tabs_busy": 0,
        "queue_depth": 0, "has_identity": False, "uptime_s": 0,
        "last_error": _state.get("boot_error"), "crash_count": 0,
        "restart_count": 0, "slots": [],
    }
    usage = usage_store.summary(days=7)
    req_snap = requests_tracker.snapshot(limit_recent=10)
    cfg = app_config.load()
    return {
        "version": app_config.VERSION,
        "listen": _listen_info(),
        "server_started_at": _state["server_started_at"],
        "server_uptime_s": int(time.time() - _state["server_started_at"]),
        "boot_error": _state.get("boot_error"),
        "worker_op": _state.get("worker_op"),
        "worker": w_snap,
        "account": session_info(_state.get("session"), _state.get("session_path")),
        "cooldown": req_snap["cooldown"],
        "active_requests": req_snap["active"],
        "usage_today": usage["today"],
        "usage_totals": usage["totals"],
        "success_rate": usage["success_rate"],
        "avg_latency_s": usage["avg_latency_s"],
        "config": cfg,
    }


@app.get("/api/admin/logs")
def admin_logs(since_seq: int = 0, level: str = "", source: str = "",
               q: str = "", limit: int = 300):
    return logs.query(since_seq=since_seq, level=level, source=source, q=q, limit=limit)


@app.post("/api/admin/logs/clear")
def admin_logs_clear():
    logs.clear()
    logs.info("server", "已清空控制台内存日志")
    return {"ok": True}


@app.get("/api/admin/account")
def admin_account():
    worker: DoubaoWorker | None = _state.get("worker")
    w_snap = worker.status_snapshot() if worker else {"state": "stopped", "ready": False, "slots": []}
    return {
        "account": session_info(_state.get("session"), _state.get("session_path")),
        "worker": w_snap,
        "desktop_cookie_db": os.path.expandvars(r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies"),
        "desktop_installed": os.path.isfile(
            os.path.expandvars(r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies")
        ),
        "session_file": _state.get("session_path"),
    }


class AccountRefreshReq(BaseModel):
    restart_worker: bool = True


@app.post("/api/admin/account/refresh")
def admin_account_refresh(req: AccountRefreshReq | None = None):
    do_restart = True if req is None else req.restart_worker
    try:
        sess = extract_session()
    except Exception as exc:
        logs.error("session", "从豆包客户端提取登录态失败: %s" % exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not sess.get("host_cookies"):
        raise HTTPException(status_code=400,
                            detail="未提取到 doubao.com 的登录 Cookie，请先登录豆包桌面客户端")
    save_session_file(sess, _state.get("session_path"))
    _state["session"] = sess
    _state["boot_error"] = None
    logs.info("session", "成功从豆包桌面客户端提取 %d 条 Cookie" % len(sess["host_cookies"]))
    if do_restart:
        restart_worker_async(sess)
    return {
        "ok": True,
        "restarting": do_restart,
        "account": session_info(sess, _state.get("session_path")),
    }


class AccountImportReq(BaseModel):
    raw: str
    restart_worker: bool = True


@app.post("/api/admin/account/import")
def admin_account_import(req: AccountImportReq):
    try:
        sess = parse_import(req.raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    save_session_file(sess, _state.get("session_path"))
    _state["session"] = sess
    _state["boot_error"] = None
    logs.info("session", "已手动导入并保存 %d 条 Cookie" % len(sess["host_cookies"]))
    if req.restart_worker:
        restart_worker_async(sess)
    return {
        "ok": True,
        "restarting": req.restart_worker,
        "account": session_info(sess, _state.get("session_path")),
    }


@app.get("/api/admin/models")
def admin_models():
    cfg = app_config.load()
    disabled = set(cfg.get("disabled_models") or [])
    default_img = cfg.get("default_image_model") or "seedream-5.5"
    usage_by_model = {m["model"]: m for m in usage_store.summary(days=14)["models"]}
    items = []
    for entry in MODEL_CATALOG:
        mid = entry["id"]
        u = usage_by_model.get(mid) or {}
        items.append({
            **entry,
            "enabled": mid not in disabled,
            "is_default": mid == default_img,
            "requests": u.get("requests", 0),
            "ok": u.get("ok", 0),
            "errors": u.get("errors", 0),
            "avg_latency_s": u.get("avg_latency_s", 0.0),
        })
    return {"models": items, "default_image_model": default_img}


class ModelToggleReq(BaseModel):
    model_id: str
    enabled: bool


@app.post("/api/admin/models/toggle")
def admin_models_toggle(req: ModelToggleReq):
    known = {e["id"] for e in MODEL_CATALOG}
    if req.model_id not in known:
        raise HTTPException(status_code=400, detail="未知模型: %s" % req.model_id)
    cfg = app_config.load()
    disabled = set(cfg.get("disabled_models") or [])
    if req.enabled:
        disabled.discard(req.model_id)
    else:
        disabled.add(req.model_id)
    app_config.update({"disabled_models": sorted(disabled)})
    logs.info("server", "模型 %s 已设为%s" % (req.model_id, "启用" if req.enabled else "停用"))
    return admin_models()


class ModelDefaultReq(BaseModel):
    model_id: str


@app.post("/api/admin/models/default")
def admin_models_default(req: ModelDefaultReq):
    valid = {e["id"] for e in MODEL_CATALOG if e["kind"] in ("image", "work")}
    if req.model_id not in valid:
        raise HTTPException(status_code=400, detail="只能将生图模型设为默认")
    app_config.update({"default_image_model": req.model_id})
    logs.info("server", "默认生图模型已设为 %s" % req.model_id)
    return admin_models()


@app.get("/api/admin/requests")
def admin_requests():
    worker: DoubaoWorker | None = _state.get("worker")
    w_snap = worker.status_snapshot() if worker else {
        "state": "stopped", "ready": False, "tabs_open": 0,
        "tabs_target": app_config.get("pages"), "tabs_busy": 0,
        "queue_depth": 0, "slots": [],
    }
    snap = requests_tracker.snapshot(limit_recent=80)
    snap["worker"] = w_snap
    return snap


@app.post("/api/admin/cooldown/clear")
def admin_cooldown_clear():
    requests_tracker.clear_cooldown()
    logs.info("server", "已手动解除风控冷却状态")
    return {"ok": True, "cooldown": requests_tracker.cooldown_status()}


@app.post("/api/admin/requests/clear")
def admin_requests_clear():
    requests_tracker.clear_recent()
    logs.info("server", "已清空最近请求历史记录")
    return {"ok": True}


@app.get("/api/admin/usage")
def admin_usage(days: int = 14):
    days = max(7, min(60, days))
    data = usage_store.summary(days=days)
    data["work_credit_per_image"] = app_config.get("work_credit_per_image")
    return data


@app.post("/api/admin/usage/reset")
def admin_usage_reset():
    usage_store.reset()
    logs.info("server", "已重置用量统计数据")
    return admin_usage()


@app.get("/api/admin/config")
def admin_get_config():
    return {
        "config": app_config.load(),
        "defaults": app_config.DEFAULTS,
        "listen": _listen_info(),
    }


@app.put("/api/admin/config")
def admin_put_config(changes: dict[str, Any]):
    try:
        new_cfg, changed = app_config.update(changes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    worker: DoubaoWorker | None = _state.get("worker")
    if worker is not None:
        worker.update_runtime_options(
            transport=new_cfg["transport"],
            auto_restart=new_cfg["auto_restart"],
            reuse_conversation=new_cfg["reuse_conversation"],
            reuse_max_turns=new_cfg["reuse_max_turns"],
        )

    needs_worker_restart = bool(set(changed) & app_config.RESTART_WORKER_KEYS)
    needs_app_restart = bool(set(changed) & app_config.RESTART_APP_KEYS)
    if changed:
        logs.info("server", "已保存服务配置，变更项: %s" % ", ".join(changed))
    return {
        "ok": True,
        "config": new_cfg,
        "changed": changed,
        "needs_worker_restart": needs_worker_restart,
        "needs_app_restart": needs_app_restart,
    }


@app.post("/api/admin/worker/start")
def admin_worker_start():
    start_worker_async()
    return {"ok": True, "action": "starting"}


@app.post("/api/admin/worker/stop")
def admin_worker_stop():
    stop_worker_async()
    return {"ok": True, "action": "stopping"}


@app.post("/api/admin/worker/restart")
def admin_worker_restart():
    restart_worker_async()
    return {"ok": True, "action": "restarting"}


@app.post("/api/admin/window/show")
def admin_window_show():
    cb = _state.get("show_window_cb")
    if callable(cb):
        try:
            cb()
            return {"ok": True, "shown": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    return {"ok": True, "shown": False}


UPDATE_CACHE_TTL_SECONDS = 1800
_update_cache_lock = threading.Lock()
_update_cache: dict[str, Any] = {
    "checked_at": 0.0,
    "data": None,
}


def _normalize_version_str(ver: str | None) -> str:
    s = str(ver or "").strip()
    if s[:1] in ("v", "V"):
        s = s[1:].strip()
    return s


def _parse_semver(ver: str | None) -> tuple[tuple[int, ...], tuple[tuple[int, int | str], ...]]:
    """Parse a semantic version like 'v0.2.1' or '0.3.0-beta1' into (core_nums, pre_tokens)."""
    s = _normalize_version_str(ver)
    if not s:
        return ((0,), ())
    s = s.split("+", 1)[0].strip()
    if "-" in s:
        core_str, pre_str = s.split("-", 1)
    else:
        core_str, pre_str = s, ""

    core_parts: list[int] = []
    for seg in core_str.split("."):
        m = re.match(r"^\s*(\d+)", seg)
        if m:
            core_parts.append(int(m.group(1)))
        elif not core_parts:
            core_parts.append(0)
    if not core_parts:
        core_parts = [0]

    pre_tokens: list[tuple[int, int | str]] = []
    if pre_str.strip():
        for chunk in re.split(r"[.\-_]+", pre_str.strip()):
            if not chunk:
                continue
            for part in re.findall(r"\d+|[A-Za-z]+", chunk):
                if part.isdigit():
                    pre_tokens.append((0, int(part)))
                else:
                    pre_tokens.append((1, part.lower()))

    return (tuple(core_parts), tuple(pre_tokens))


def compare_versions(a: str | None, b: str | None) -> int:
    """Compare two semantic versions. Returns -1 if a < b, 0 if a == b, 1 if a > b."""
    core_a, pre_a = _parse_semver(a)
    core_b, pre_b = _parse_semver(b)
    max_len = max(len(core_a), len(core_b))
    padded_a = core_a + (0,) * (max_len - len(core_a))
    padded_b = core_b + (0,) * (max_len - len(core_b))
    if padded_a != padded_b:
        return -1 if padded_a < padded_b else 1
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    if pre_a != pre_b:
        return -1 if pre_a < pre_b else 1
    return 0


def _github_repo_url() -> str:
    return f"https://github.com/{app_config.GITHUB_REPO}"


def _github_releases_url() -> str:
    return f"https://github.com/{app_config.GITHUB_REPO}/releases"


def _html_to_markdown_text(raw_html: str) -> str:
    """Convert simple GitHub Atom release HTML content into readable Markdown."""
    import html as _html
    text = raw_html or ""
    text = re.sub(r"(?is)<h[1-6][^>]*>(.*?)</h[1-6]>", r"\n### \1\n", text)
    text = re.sub(r"(?is)<li[^>]*>(.*?)</li>", r"\n- \1", text)
    text = re.sub(r"(?is)<code[^>]*>(.*?)</code>", r"`\1`", text)
    text = re.sub(r"(?is)<(strong|b)[^>]*>(.*?)</\1>", r"**\2**", text)
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)</p>", "\n\n", text)
    text = re.sub(r"(?is)<[^>]+>", "", text)
    text = _html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _fetch_github_release_from_atom(client: httpx.Client, headers: dict[str, str],
                                    fallback_url: str, checked_ts: int) -> dict[str, Any] | None:
    """Fallback to GitHub's public releases.atom feed when api.github.com is rate-limited."""
    import xml.etree.ElementTree as ET
    atom_url = f"https://github.com/{app_config.GITHUB_REPO}/releases.atom"
    resp = client.get(atom_url, headers={"User-Agent": headers.get("User-Agent", "Doubao2API")})
    if resp.status_code != 200:
        return None
    root = ET.fromstring(resp.text)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = root.find("a:entry", ns)
    if entry is None:
        return None
    link_el = entry.find("a:link", ns)
    release_url = (link_el.attrib.get("href") if link_el is not None else "") or fallback_url
    tag_name = ""
    m = re.search(r"/releases/tag/([^/?#]+)$", release_url)
    if m:
        tag_name = m.group(1).strip()
    if not tag_name:
        id_text = (entry.findtext("a:id", "", ns) or "").strip()
        if "/" in id_text:
            tag_name = id_text.rsplit("/", 1)[-1].strip()
    latest_ver = _normalize_version_str(tag_name)
    if not latest_ver:
        return None
    release_name = (entry.findtext("a:title", "", ns) or tag_name).strip()
    published_at = (entry.findtext("a:updated", "", ns) or "").strip()
    raw_content = entry.findtext("a:content", "", ns) or ""
    release_notes = _html_to_markdown_text(raw_content)

    # Best-effort parse release assets from GitHub expanded_assets fragment (no API quota cost)
    assets: list[dict[str, Any]] = []
    try:
        ea_url = f"https://github.com/{app_config.GITHUB_REPO}/releases/expanded_assets/{tag_name}"
        ea_resp = client.get(ea_url, headers={"User-Agent": headers.get("User-Agent", "Doubao2API")})
        if ea_resp.status_code == 200:
            for href in re.findall(r'href="(/[^"]+/releases/download/[^"]+\.zip)"', ea_resp.text):
                name = href.rsplit("/", 1)[-1]
                assets.append({
                    "name": name,
                    "size": 0,
                    "download_url": f"https://github.com{href}",
                })
    except Exception:
        pass

    has_update = compare_versions(app_config.VERSION, latest_ver) < 0
    return {
        "ok": True,
        "current_version": app_config.VERSION,
        "latest_version": latest_ver,
        "has_update": has_update,
        "release_name": release_name,
        "release_notes": release_notes,
        "release_url": release_url,
        "published_at": published_at,
        "assets": assets,
        "checked_at": checked_ts,
        "error": "",
    }


def check_github_update(force: bool = False) -> dict[str, Any]:
    """Check latest GitHub Release with a thread-safe 30-minute in-memory cache."""
    now = time.time()
    if not force:
        with _update_cache_lock:
            cached = _update_cache.get("data")
            checked_at = float(_update_cache.get("checked_at") or 0.0)
            if cached is not None and (now - checked_at) < UPDATE_CACHE_TTL_SECONDS:
                res = dict(cached)
                res["current_version"] = app_config.VERSION
                if res.get("latest_version"):
                    res["has_update"] = compare_versions(app_config.VERSION, res["latest_version"]) < 0
                return res

    api_url = f"https://api.github.com/repos/{app_config.GITHUB_REPO}/releases/latest"
    fallback_url = _github_releases_url()
    checked_ts = int(now)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Doubao2API/{app_config.VERSION}",
    }

    error_msg = ""
    payload: dict[str, Any] | None = None
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(api_url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                tag_name = str(data.get("tag_name") or "").strip()
                latest_ver = _normalize_version_str(tag_name)
                release_name = str(data.get("name") or tag_name or "").strip()
                release_notes = str(data.get("body") or "")
                release_url = str(data.get("html_url") or fallback_url).strip() or fallback_url
                published_at = str(data.get("published_at") or "")
                assets: list[dict[str, Any]] = []
                for item in (data.get("assets") or []):
                    if not isinstance(item, dict):
                        continue
                    assets.append({
                        "name": str(item.get("name") or ""),
                        "size": int(item.get("size") or 0),
                        "download_url": str(item.get("browser_download_url") or ""),
                    })
                has_update = bool(latest_ver) and compare_versions(app_config.VERSION, latest_ver) < 0
                payload = {
                    "ok": True,
                    "current_version": app_config.VERSION,
                    "latest_version": latest_ver,
                    "has_update": has_update,
                    "release_name": release_name,
                    "release_notes": release_notes,
                    "release_url": release_url,
                    "published_at": published_at,
                    "assets": assets,
                    "checked_at": checked_ts,
                    "error": "",
                }
            elif resp.status_code in (403, 429):
                payload = _fetch_github_release_from_atom(client, headers, fallback_url, checked_ts)
                if payload is None:
                    error_msg = "GitHub API 请求受限，请稍后再试"
            elif resp.status_code == 404:
                error_msg = "GitHub 仓库暂未发布正式发行版本"
            else:
                error_msg = f"检查更新失败（GitHub 返回 HTTP {resp.status_code}）"
    except httpx.TimeoutException:
        error_msg = "连接 GitHub 超时，请检查网络或代理设置"
    except httpx.RequestError:
        error_msg = "无法连接 GitHub，请检查网络连接后重试"
    except Exception as exc:
        error_msg = f"检查更新失败：{exc}"

    if payload is not None:
        with _update_cache_lock:
            _update_cache["checked_at"] = now
            _update_cache["data"] = dict(payload)
        return payload

    return {
        "ok": False,
        "current_version": app_config.VERSION,
        "latest_version": "",
        "has_update": False,
        "release_name": "",
        "release_notes": "",
        "release_url": fallback_url,
        "published_at": "",
        "assets": [],
        "checked_at": checked_ts,
        "error": error_msg or "检查更新失败，请稍后重试",
    }


@app.get("/api/admin/update/check")
def admin_update_check(force: str = "false"):
    is_force = str(force or "").strip().lower() in ("1", "true", "yes", "on")
    return check_github_update(force=is_force)


@app.get("/api/admin/version")
def admin_version():
    camoufox_exe = os.path.join(HERE, "camoufox", "camoufox.exe")
    camoufox_present = os.path.isfile(camoufox_exe)
    if not camoufox_present:
        try:
            from camoufox.pkgman import launch_path
            sys_exe = launch_path()
            if sys_exe and os.path.isfile(sys_exe):
                camoufox_exe = sys_exe
                camoufox_present = True
        except Exception:
            pass
    return {
        "version": app_config.VERSION,
        "repo_url": _github_repo_url(),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "workspace": HERE,
        "config_path": app_config.CONFIG_PATH,
        "session_path": _state.get("session_path"),
        "log_dir": app_config.LOG_DIR,
        "data_dir": app_config.DATA_DIR,
        "camoufox_present": camoufox_present,
        "camoufox_path": camoufox_exe,
        "listen": _listen_info(),
    }


# --------------------------------------------------------------------------
# Server bootstrap & CLI entrypoint


def prepare_runtime(*, listen: str | None = None,
                    session_path: str | None = None,
                    headless_override: bool | None = None,
                    refresh_session: bool = False,
                    auto_start_worker: bool = True) -> tuple[str, int]:
    """Initialise config, session and async browser worker; return (host, port)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    app_config.ensure_dirs()
    cfg = app_config.load()
    if listen:
        h, _, p = listen.rpartition(":")
        host = h or "127.0.0.1"
        port_num = int(p)
    else:
        host = cfg["host"]
        port_num = int(cfg["port"])

    _state["listen_host"] = host
    _state["listen_port"] = port_num
    _state["session_path"] = session_path or app_config.SESSION_PATH
    _state["server_started_at"] = int(time.time())

    sess = load_or_extract_session(_state["session_path"], force_refresh=refresh_session)
    _state["session"] = sess
    if auto_start_worker:
        start_worker_async(session=sess, headless_override=headless_override)
    return host, port_num


def shutdown_runtime() -> None:
    worker: DoubaoWorker | None = _state.get("worker")
    if worker is not None:
        logs.info("server", "正在关闭浏览器工作进程…")
        try:
            worker.stop()
        except Exception:
            pass


def check_port_available(host: str, port_num: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, port_num))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Doubao2API — OpenAI-compatible Doubao proxy & console")
    ap.add_argument("--listen", default=None, help="override host:port from config.json")
    ap.add_argument("--session", default=app_config.SESSION_PATH)
    ap.add_argument("--headless", dest="headless", action="store_true", default=None)
    ap.add_argument("--show-browser", dest="headless", action="store_false")
    ap.add_argument("--refresh-session", action="store_true",
                    help="re-extract cookies from the desktop client before starting")
    ap.add_argument("--no-worker", action="store_true",
                    help="start HTTP console without launching the browser immediately")
    args = ap.parse_args()

    cfg = app_config.load()
    if args.listen:
        host, _, port_str = args.listen.rpartition(":")
        host = host or "127.0.0.1"
        port_num = int(port_str)
    else:
        host, port_num = cfg["host"], int(cfg["port"])

    if not check_port_available(host, port_num):
        print("[doubao2api] 端口 %d 已被占用（可能已有另一个 doubao2api 正在运行）。" % port_num)
        print("            你也可以直接打开 http://127.0.0.1:%d/ 查看控制台，" % port_num)
        print("            或用其它端口启动：python -I doubao_server.py --listen 127.0.0.1:2078")
        return 2

    prepare_runtime(
        listen="%s:%d" % (host, port_num),
        session_path=args.session,
        headless_override=args.headless,
        refresh_session=args.refresh_session,
        auto_start_worker=not args.no_worker,
    )

    logs.info("server", "HTTP 服务与管理界面已启动 -> http://%s:%d/" % (
        "127.0.0.1" if host == "0.0.0.0" else host, port_num))

    import uvicorn
    try:
        uvicorn.run(app, host=host, port=port_num, log_level="warning")
    finally:
        shutdown_runtime()
    return 0


if __name__ == "__main__":
    sys.exit(main())
