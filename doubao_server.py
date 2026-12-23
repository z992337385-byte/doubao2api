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
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hmac
import inspect
import ipaddress
import json
import math
import os
import re
import socket
import sys
import threading
import time
import uuid
from typing import Any
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Prevent numpy/OpenBLAS (imported transitively by camoufox/browserforge) from
# pre-committing ~500 MB of unused multi-thread BLAS buffers on multi-core CPUs.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders

import app_config
import telemetry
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
        "model_item_key": "0",
        "description": "豆包标准对话模型，支持日常纯文本问答与流式输出",
        "aliases": [],
    },
    {
        "id": "doubao-pro",
        "backend": "Doubao Pro",
        "kind": "chat",
        "billing": "free",
        "model_item_key": "0",
        "description": "豆包对话兼容别名（当前映射至豆包网页默认对话通道）",
        "aliases": [],
    },
    {
        "id": "doubao-2.1-pro",
        "backend": "Doubao 2.1 Pro",
        "kind": "chat",
        "billing": "free",
        "model_item_key": "0",
        "description": "豆包 2.1 Pro 兼容别名（当前映射至豆包网页默认对话通道）",
        "aliases": [],
    },
]

IMAGE_MODELS: dict[str, str] = {}
TEXT_MODELS: dict[str, str] = {}
TEXT_MODEL_KEYS: dict[str, str] = {}
WORK_MODE_ALIASES: set[str] = set()
ALIAS_TO_CANONICAL: dict[str, str] = {}
CATALOG_BY_ID: dict[str, dict[str, Any]] = {}

for _entry in MODEL_CATALOG:
    _cid = _entry["id"]
    CATALOG_BY_ID[_cid] = _entry
    _all_ids = [_cid] + list(_entry.get("aliases") or [])
    for _mid in _all_ids:
        ALIAS_TO_CANONICAL[_mid] = _cid
        if _entry["kind"] == "image":
            IMAGE_MODELS[_mid] = _entry["backend"]
        elif _entry["kind"] == "work":
            WORK_MODE_ALIASES.add(_mid)
        elif _entry["kind"] == "chat":
            TEXT_MODELS[_mid] = _entry["backend"]
            TEXT_MODEL_KEYS[_mid] = str(_entry.get("model_item_key") or "0")

_RATIO_TABLE = [
    ((1, 1), "1:1"),
    ((4, 3), "4:3"), ((3, 4), "3:4"),
    ((3, 2), "3:2"), ((2, 3), "2:3"),
    ((16, 9), "16:9"), ((9, 16), "9:16"),
    ((21, 9), "21:9"), ((9, 21), "9:21"),
]
_VALID_RATIO_LABELS = {label for _, label in _RATIO_TABLE}

IMAGE_SHORT_WAIT = 18.0
CHAT_SHORT_WAIT = 15.0
KEEPALIVE_SECONDS = 10.0

_MODELS_CREATED_AT = int(time.time())

MAX_V1_BODY_BYTES = 2 * 1024 * 1024          # 2 MB
MAX_IMPORT_BODY_BYTES = 512 * 1024           # 512 KB
MAX_ADMIN_BODY_BYTES = 1 * 1024 * 1024       # 1 MB
MAX_IMAGE_BYTES = 25 * 1024 * 1024           # 25 MB
MAX_IMAGE_REDIRECTS = 3
MAX_LOG_STREAMS = 16

_ALLOWED_IMAGE_DOMAIN_SUFFIXES = (
    ".byteimg.com",
    ".ibyteimg.com",
    ".bytecdn.cn",
    ".bytetos.com",
    ".bytegoofy.com",
    ".bytedance.com",
    ".bytedance.net",
    ".doubao.com",
    ".volces.com",
    ".volccdn.com",
    ".pstatp.com",
    ".toutiaoimg.com",
    ".douyinpic.com",
    ".snssdk.com",
)

_TRANSIENT_EMPTY_HINTS = (
    "出了点问题",
    "请稍后重试",
    "稍后再试",
    "服务繁忙",
    "系统繁忙",
    "网络异常",
    "贴了两组不同剧情",
    "锁定生成哪一张",
)
_REFUSAL_HINTS = (
    "无法生成你要求的内容",
    "违反",
    "不符合安全",
    "敏感内容",
    "不能生成",
)
_QUOTA_HINTS = (
    "免费额度已用完",
    "今日图片生成免费额度",
    "免费生图额度已用完",
    "额度已用完",
    "今日次数已用完",
    "今日次数已达上限",
    "开通订阅畅享",
    "升级会员解锁更多额度",
    "daily image quota",
    "free quota exhausted",
    "quota exceeded",
)


def _nearest_ratio(w: float, h: float) -> str:
    if w <= 0 or h <= 0:
        return "auto"
    target = w / h
    best, best_rel = "auto", 0.16
    for (rw, rh), label in _RATIO_TABLE:
        ref = rw / rh
        rel = abs(target - ref) / max(target, ref)
        if rel < best_rel:
            best, best_rel = label, rel
    return best


def size_to_ratio(size: str | None) -> str:
    """Turn '1536x1024' or '16:9' into a validated ratio Doubao understands."""
    raw = (size or "").strip().lower()
    if not raw or raw == "auto":
        return "auto"
    if raw in _VALID_RATIO_LABELS:
        return raw
    m_colon = re.match(r"^(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$", raw)
    if m_colon:
        return _nearest_ratio(float(m_colon.group(1)), float(m_colon.group(2)))
    m = re.match(r"^(\d+)\s*[x×*]\s*(\d+)$", raw)
    if not m:
        return "auto"
    return _nearest_ratio(float(m.group(1)), float(m.group(2)))


app = FastAPI(title="Doubao2API", version=app_config.VERSION)

os.makedirs(app_config.STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=app_config.STATIC_DIR), name="static")

_img_http_lock = threading.Lock()
_img_http_client: httpx.Client | None = None

_executor_lock = threading.Lock()
_worker_executor: ThreadPoolExecutor | None = None
_img_download_executor: ThreadPoolExecutor | None = None


def _get_worker_executor() -> ThreadPoolExecutor:
    global _worker_executor
    with _executor_lock:
        if _worker_executor is None:
            _worker_executor = ThreadPoolExecutor(
                max_workers=24, thread_name_prefix="doubao-req"
            )
        return _worker_executor


def _get_img_download_executor() -> ThreadPoolExecutor:
    global _img_download_executor
    with _executor_lock:
        if _img_download_executor is None:
            _img_download_executor = ThreadPoolExecutor(
                max_workers=12, thread_name_prefix="doubao-img"
            )
        return _img_download_executor


def _shutdown_executors() -> None:
    global _worker_executor, _img_download_executor
    with _executor_lock:
        ex_w, _worker_executor = _worker_executor, None
        ex_i, _img_download_executor = _img_download_executor, None
    for ex in (ex_w, ex_i):
        if ex is not None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass


def _get_image_http_client() -> httpx.Client:
    global _img_http_client
    with _img_http_lock:
        if _img_http_client is None or _img_http_client.is_closed:
            _img_http_client = httpx.Client(
                follow_redirects=False,
                timeout=httpx.Timeout(120.0, connect=15.0),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return _img_http_client


def _detect_image_mime(raw: bytes) -> str:
    if not raw:
        raise ValueError("图片数据为空")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        box_size = int.from_bytes(raw[:4], "big")
        box_end = min(len(raw), max(16, min(box_size, 128)))
        major = raw[8:12]
        brands = {major}
        for i in range(16, box_end - 3, 4):
            brands.add(raw[i : i + 4])
        if major in (b"avif", b"avis") or (brands & {b"avif", b"avis"}):
            return "image/avif"
        if major in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1") or (
            brands & {b"heic", b"heix", b"mif1", b"msf1"}
        ):
            return "image/heif"
    raise ValueError("下载内容魔数校验未通过，不是受支持的图片格式")


def _estimate_tokens(text: str) -> int:
    """Lightweight token estimate (CJK ~0.8 tok/char, other ~0.28 tok/char)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(math.ceil(cjk * 0.8 + other * 0.28)))


class _ClientDisconnectedError(Exception):
    """Raised when the HTTP client closes the connection mid-request."""


class _ImageValidationError(ValueError):
    """Non-retryable validation/SSRF failure during image download."""


class OpenAIHTTPException(HTTPException):
    """HTTPException carrying OpenAI-compatible error_type, param, and string code."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        error_type: str | None = None,
        param: str | None = None,
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.error_type = error_type
        self.param = param
        self.code = code


def _openai_error_type(status_code: int) -> str:
    if status_code == 401:
        return "authentication_error"
    if status_code == 403:
        return "permission_error"
    if status_code == 404:
        return "not_found_error"
    if status_code == 429:
        return "rate_limit_error"
    if 400 <= status_code < 500:
        return "invalid_request_error"
    return "server_error"


def _default_error_code(status_code: int) -> str | None:
    return {
        400: "invalid_request",
        401: "invalid_api_key",
        403: "permission_denied",
        404: "not_found",
        413: "request_too_large",
        429: "rate_limit_exceeded",
        500: "internal_server_error",
        502: "upstream_error",
        503: "service_unavailable",
        504: "gateway_timeout",
    }.get(status_code)


def _openai_error_payload(
    message: str,
    err_type: str,
    *,
    param: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": err_type,
            "param": param,
            "code": code,
        }
    }


def _is_loopback_client(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def _parse_host_port(
    netloc: str, default_port: int | None = None
) -> tuple[str, int | None] | None:
    """Strictly parse 'host[:port]' or '[::1][:port]'; reject userinfo, paths, bad ports."""
    raw = (netloc or "").strip()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t", "\r", "\n", "?", "#")):
        return None
    try:
        parsed = urlsplit("http://" + raw)
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path or parsed.query or parsed.fragment:
            return None
        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            return None
        port = parsed.port
        return hostname, (port if port is not None else default_port)
    except ValueError:
        return None


def _is_allowed_host(host_header: str, *, is_local: bool = True) -> bool:
    """Block DNS Rebinding by allowing only loopback hosts or the configured bind host."""
    parsed = _parse_host_port(host_header)
    if parsed is None:
        return False
    hostname, _port = parsed
    allowed = {"127.0.0.1", "localhost", "::1"}
    listen_host = str(_state.get("listen_host") or "").strip().lower().strip("[]")
    if listen_host and listen_host not in ("0.0.0.0", "::", "*"):
        allowed.add(listen_host)
    if hostname in allowed:
        return True
    # When explicitly bound to 0.0.0.0 / :: and accessed from a non-loopback LAN client
    # (which still must pass admin_password authentication), allow direct IP literal Hosts
    # while continuing to reject arbitrary domain names.
    if not is_local and listen_host in ("0.0.0.0", "::"):
        try:
            ipaddress.ip_address(hostname)
            return True
        except ValueError:
            return False
    return False


def _is_same_origin(request: Request, origin: str) -> bool:
    """True when Origin matches an allowed Host (blocks cross-site CSRF & DNS Rebinding)."""
    try:
        parsed = urlsplit((origin or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        req_host_raw = (request.headers.get("host") or "").strip()
        if not req_host_raw:
            return False
        is_local = _is_loopback_client(request)
        if not _is_allowed_host(req_host_raw, is_local=is_local):
            return False
        default_port = 443 if parsed.scheme == "https" else 80
        origin_hp = _parse_host_port(parsed.netloc, default_port=default_port)
        req_hp = _parse_host_port(req_host_raw, default_port=default_port)
        if origin_hp is None or req_hp is None:
            return False
        o_host, o_port = origin_hp
        r_host, r_port = req_hp
        if o_port != r_port:
            return False
        if o_host == r_host:
            return True
        loopbacks = {"127.0.0.1", "localhost", "::1"}
        return o_host in loopbacks and r_host in loopbacks
    except Exception:
        return False


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "****"
    return s[:6] + "****" + s[-4:]


def _public_config(cfg: dict[str, Any], *, mask_api_key: bool = False) -> dict[str, Any]:
    """Return a copy of config without plaintext admin_password (and optionally without plaintext api_key)."""
    out = dict(cfg)
    has_pwd = bool((out.get("admin_password") or "").strip())
    out["admin_password"] = ""
    out["admin_password_set"] = has_pwd
    raw_key = (out.get("api_key") or "").strip()
    out["has_api_key"] = bool(raw_key)
    out["api_key_masked"] = _mask_secret(raw_key)
    out.setdefault("cors_allow_origins", [])
    if mask_api_key:
        out.pop("api_key", None)
    return out


def _resolve_public_cors(request: Request, cfg: dict[str, Any]) -> tuple[bool, str | None]:
    """Evaluate CORS policy for /v1/* and /healthz.

    Returns (allowed, acao_header_or_None).
    - If api_key is empty AND cors_allow_origins is empty: never return '*' and block
      cross-origin browser requests (prevents arbitrary web pages from spending local credits).
    - If cors_allow_origins is non-empty: enforce whitelist (supporting '*').
    - If api_key is non-empty and cors_allow_origins is empty: allow '*'.
    """
    origin = (request.headers.get("origin") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    raw_list = cfg.get("cors_allow_origins") or []
    allow_list = [str(o).strip().rstrip("/") for o in raw_list if str(o).strip()]

    if allow_list:
        if "*" in allow_list:
            return True, "*"
        if not origin:
            return True, None
        if _is_same_origin(request, origin):
            return True, None
        origin_norm = origin.rstrip("/")
        if any(origin_norm.lower() == item.lower() for item in allow_list):
            return True, origin
        return False, None

    if api_key:
        return True, "*"

    if not origin:
        return True, None
    if _is_same_origin(request, origin):
        return True, None
    return False, None


def _apply_cors_headers(headers: MutableHeaders, allow_origin: str | None) -> None:
    if not allow_origin:
        return
    headers["Access-Control-Allow-Origin"] = allow_origin
    headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    headers["Access-Control-Allow-Headers"] = "*"
    if allow_origin != "*":
        existing_vary = headers.get("Vary") or ""
        if "origin" not in existing_vary.lower():
            headers["Vary"] = (existing_vary + ", Origin").lstrip(", ")


class _BodySizeLimitMiddleware:
    """Pure ASGI body size limiter enforcing caps on both Content-Length and chunked streams."""

    def __init__(self, asgi_app) -> None:
        self.app = asgi_app

    @staticmethod
    def _limit_for_path(path: str) -> int | None:
        if path.startswith("/v1/"):
            return MAX_V1_BODY_BYTES
        if path == "/api/admin/account/import":
            return MAX_IMPORT_BODY_BYTES
        if path.startswith("/api/admin/"):
            return MAX_ADMIN_BODY_BYTES
        return None

    @staticmethod
    async def _send_error(scope, receive, send, path: str, status_code: int, message: str, code: str) -> None:
        if path.startswith("/v1/"):
            body = _openai_error_payload(
                message, _openai_error_type(status_code), param=None, code=code
            )
        else:
            body = {"detail": message}
        resp = JSONResponse(status_code=status_code, content=body)
        await resp(scope, receive, send)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = (scope.get("method") or "GET").upper()
        if method not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        limit = self._limit_for_path(path)
        if limit is None:
            await self.app(scope, receive, send)
            return

        # Fast-path check Content-Length if present.
        for k, v in scope.get("headers") or ():
            if k.lower() == b"content-length":
                try:
                    cl = int(v.decode("ascii").strip())
                    if cl < 0:
                        raise ValueError("negative")
                except (UnicodeDecodeError, ValueError):
                    await self._send_error(
                        scope, receive, send, path, 400, "无效的 Content-Length 请求头", "invalid_request"
                    )
                    return
                if cl > limit:
                    await self._send_error(
                        scope, receive, send, path, 413,
                        "请求体过大，超过上限（%d KB）" % (limit // 1024),
                        "request_too_large",
                    )
                    return
                break

        # Enforce actual streamed body size (guards chunked transfer / spoofed Content-Length).
        buf = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                return
            if msg_type != "http.request":
                continue
            chunk = message.get("body") or b""
            if len(buf) + len(chunk) > limit:
                await self._send_error(
                    scope, receive, send, path, 413,
                    "请求体过大，超过上限（%d KB）" % (limit // 1024),
                    "request_too_large",
                )
                return
            buf.extend(chunk)
            more_body = bool(message.get("more_body", False))

        body_bytes = bytes(buf)
        body_sent = False

        async def replay_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            # Forward subsequent calls so request.is_disconnected() sees real http.disconnect.
            return await receive()

        await self.app(scope, replay_receive, send)


class _SecurityAndCorsMiddleware:
    """Pure ASGI auth, DNS-Rebinding guard, CORS policy and security headers middleware."""

    def __init__(self, asgi_app) -> None:
        self.app = asgi_app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        path = request.url.path
        is_public_api = path.startswith("/v1/") or path == "/healthz"
        cfg = app_config.load()
        cors_allow_origin: str | None = None

        if is_public_api:
            cors_ok, cors_allow_origin = _resolve_public_cors(request, cfg)
            if request.method == "OPTIONS":
                if not cors_ok:
                    resp = JSONResponse(
                        status_code=403,
                        content=_openai_error_payload(
                            "跨站预检请求被拒绝：当前未配置 API Key 或允许的 CORS 来源",
                            "permission_error",
                            param=None,
                            code="cors_forbidden",
                        ),
                    )
                    await resp(scope, receive, send)
                    return
                resp = Response(status_code=204)
                _apply_cors_headers(resp.headers, cors_allow_origin)
                await resp(scope, receive, send)
                return
            if not cors_ok:
                resp = JSONResponse(
                    status_code=403,
                    content=_openai_error_payload(
                        "跨站请求被拒绝：未配置 API Key 时禁止外部网页访问本地推理接口",
                        "permission_error",
                        param=None,
                        code="cors_forbidden",
                    ),
                )
                await resp(scope, receive, send)
                return

        if path.startswith("/api/admin/"):
            is_local = _is_loopback_client(request)
            req_host = (request.headers.get("host") or "").strip()
            if not _is_allowed_host(req_host, is_local=is_local):
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "非法 Host 请求头，已拦截疑似 DNS Rebinding 访问"},
                )
                await resp(scope, receive, send)
                return

            origin = (request.headers.get("origin") or "").strip()
            if origin and not _is_same_origin(request, origin):
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "管理接口禁止跨站访问"},
                )
                await resp(scope, receive, send)
                return

            if path == "/api/admin/window/show":
                if not is_local:
                    resp = JSONResponse(
                        status_code=403, content={"detail": "仅允许本机唤醒桌面窗口"}
                    )
                    await resp(scope, receive, send)
                    return
            elif path != "/api/admin/auth/status":
                admin_pwd = (cfg.get("admin_password") or "").strip()
                supplied = (request.headers.get("x-admin-token") or "").strip()
                if not supplied:
                    auth = (request.headers.get("authorization") or "").strip()
                    if auth.lower().startswith("bearer "):
                        supplied = auth[7:].strip()

                if admin_pwd:
                    # Explicit admin password protects remote clients; loopback stays
                    # seamless unless the caller supplies an explicit wrong token.
                    if not is_local or supplied:
                        if not supplied or not hmac.compare_digest(supplied, admin_pwd):
                            resp = JSONResponse(
                                status_code=401,
                                content={"detail": "管理控制台已开启访问密码，请先输入管理密码"},
                            )
                            await resp(scope, receive, send)
                            return
                elif not is_local:
                    # Never allow inference api_key to escalate to admin access.
                    resp = JSONResponse(
                        status_code=403,
                        content={
                            "detail": "管理接口仅允许本机访问；未设置管理密码时禁止远程访问，请先在本机“服务配置”中设置管理密码"
                        },
                    )
                    await resp(scope, receive, send)
                    return

        async def send_wrapper(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if is_public_api and cors_allow_origin:
                    _apply_cors_headers(headers, cors_allow_origin)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if path == "/" or path.startswith("/static/"):
                    headers.setdefault("X-Frame-Options", "SAMEORIGIN")
                if path.startswith("/static/"):
                    headers["Cache-Control"] = "no-cache, must-revalidate"
            await send(message)

        await self.app(scope, receive, send_wrapper)


# Registered inner-to-outer: _SecurityAndCorsMiddleware wraps _BodySizeLimitMiddleware.
app.add_middleware(_BodySizeLimitMiddleware)
app.add_middleware(_SecurityAndCorsMiddleware)

_state: dict[str, Any] = {
    "worker": None,
    "session": None,
    "session_path": app_config.SESSION_PATH,
    "listen_host": "127.0.0.1",
    "listen_port": 2077,
    "server_started_at": int(time.time()),
    "boot_error": None,
    "session_expired": False,
    "worker_op": None,   # starting | stopping | restarting | refreshing
    "pending_worker_restart": False,
    "pending_app_restart": False,
    "shutting_down": False,
    "show_window_cb": None,
}
_shutting_down = False
_worker_state_lock = threading.Lock()
_worker_op_lock = threading.Lock()
_admin_pwd_lock = threading.Lock()

_inflight_lock = threading.Lock()
_inflight_count = 0

_log_streams_lock = threading.Lock()
_active_log_streams = 0

_fallback_fetch_lock = threading.Lock()
_fallback_fetch_blocked_until: float = 0.0
_fallback_fetch_risk_hits: int = 0


def set_show_window_callback(cb) -> None:
    _state["show_window_cb"] = cb


# --------------------------------------------------------------------------
# Cross-module compatibility adapters (app_config / telemetry / DoubaoWorker)


def _mutate_config(fn) -> Any:
    """Atomically mutate config via app_config.mutate when available, else load+update."""
    mutate_fn = getattr(app_config, "mutate", None)
    if callable(mutate_fn):
        return mutate_fn(fn)
    cfg = app_config.load()
    res = fn(cfg)
    target = res if isinstance(res, dict) else cfg
    return app_config.update(target)


def _get_cooldown_obj():
    return (
        getattr(telemetry, "cooldown", None)
        or getattr(requests_tracker, "cooldown", None)
        or requests_tracker
    )


def _cooldown_is_cooling_down() -> tuple[bool, float, str]:
    for obj in (_get_cooldown_obj(), requests_tracker):
        fn = getattr(obj, "is_cooling_down", None)
        if callable(fn):
            try:
                res = fn()
                if isinstance(res, tuple) and len(res) == 3:
                    return bool(res[0]), float(res[1]), str(res[2] or "")
            except Exception:
                pass
    cd = requests_tracker.cooldown_status()
    return bool(cd.get("active")), float(cd.get("remaining_s") or 0.0), str(cd.get("reason") or "")


def _on_worker_fetch_risk(reason: str) -> float:
    for obj in (_get_cooldown_obj(), requests_tracker):
        fn = getattr(obj, "record_fetch_risk", None)
        if callable(fn):
            try:
                return float(fn(reason))
            except Exception:
                pass
    global _fallback_fetch_blocked_until, _fallback_fetch_risk_hits
    with _fallback_fetch_lock:
        _fallback_fetch_risk_hits += 1
        dur = min(14400.0, 1800.0 * (2 ** min(_fallback_fetch_risk_hits - 1, 3)))
        _fallback_fetch_blocked_until = max(_fallback_fetch_blocked_until, time.time() + dur)
        return _fallback_fetch_blocked_until


def _cooldown_fetch_blocked_remaining() -> float:
    for obj in (_get_cooldown_obj(), requests_tracker):
        fn = getattr(obj, "fetch_blocked_remaining", None)
        if callable(fn):
            try:
                return max(0.0, float(fn()))
            except Exception:
                pass
    with _fallback_fetch_lock:
        return max(0.0, _fallback_fetch_blocked_until - time.time())


def _cooldown_reset_fetch_risk() -> None:
    global _fallback_fetch_blocked_until, _fallback_fetch_risk_hits
    for obj in (_get_cooldown_obj(), requests_tracker):
        fn = getattr(obj, "reset_fetch_risk", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    with _fallback_fetch_lock:
        _fallback_fetch_blocked_until = 0.0
        _fallback_fetch_risk_hits = 0


def _on_worker_session_expired() -> None:
    _state["session_expired"] = True
    _state["boot_error"] = "豆包登录态已失效或过期，请在“账户”页面重新提取或粘贴导入 Cookie"
    logs.error("session", "检测到豆包登录态已失效，请重新提取或粘贴导入 Cookie")


def _reap_stale_active() -> None:
    fn = getattr(requests_tracker, "reap_stale_active", None)
    if callable(fn):
        try:
            fn(max_age_s=600)
        except Exception:
            pass


def _list_recent_requests(*, limit: int = 150, summary_only: bool = False) -> list[dict[str, Any]]:
    fn = getattr(requests_tracker, "list_recent", None)
    if callable(fn):
        try:
            return list(fn(limit=limit, summary_only=summary_only))
        except Exception:
            pass
    items = list(requests_tracker.snapshot(limit_recent=limit).get("recent") or [])
    if not summary_only:
        return items
    out: list[dict[str, Any]] = []
    for item in items:
        d = dict(item)
        d.pop("prompt_full", None)
        d.pop("error_full", None)
        out.append(d)
    return out


def _get_request_detail(req_id: str) -> dict[str, Any] | None:
    fn = getattr(requests_tracker, "get_request", None)
    if callable(fn):
        try:
            res = fn(req_id)
            if res is not None:
                return dict(res)
        except Exception:
            pass
    snap = requests_tracker.snapshot(limit_recent=150)
    for bucket in (snap.get("active") or (), snap.get("recent") or ()):
        for item in bucket:
            if item.get("id") == req_id:
                return dict(item)
    return None


def _worker_queue_depth(worker: DoubaoWorker | None) -> int:
    if worker is None:
        return 0
    fn = getattr(worker, "queue_depth", None)
    if callable(fn):
        try:
            return max(0, int(fn()))
        except Exception:
            pass
    try:
        snap = worker.status_snapshot()
        return max(0, int(snap.get("queue_depth") or 0) + int(snap.get("tabs_busy") or 0))
    except Exception:
        return 0


def _build_worker(sess: dict, cfg: dict[str, Any], *, headless: bool) -> DoubaoWorker:
    kwargs: dict[str, Any] = {
        "headless": headless,
        "log": _worker_log,
        "pages": cfg["pages"],
        "transport": cfg["transport"],
        "auto_restart": cfg["auto_restart"],
        "reuse_conversation": cfg["reuse_conversation"],
        "reuse_max_turns": cfg["reuse_max_turns"],
        "inject_single_image_guard": cfg["inject_single_image_guard"],
        "user_data_dir": app_config.BROWSER_PROFILE_DIR,
    }
    optional_hooks = {
        "cooldown_checker": _cooldown_is_cooling_down,
        "on_fetch_risk": _on_worker_fetch_risk,
        "fetch_blocked_getter": _cooldown_fetch_blocked_remaining,
        "on_session_expired": _on_worker_session_expired,
    }
    try:
        sig = inspect.signature(DoubaoWorker.__init__)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        for k, v in optional_hooks.items():
            if has_var_kw or k in sig.parameters:
                kwargs[k] = v
    except (TypeError, ValueError):
        kwargs.update(optional_hooks)
    return DoubaoWorker(sess, **kwargs)


def _sync_worker_runtime_options(worker: DoubaoWorker, cfg: dict[str, Any]) -> None:
    worker.update_runtime_options(
        transport=cfg["transport"],
        auto_restart=cfg["auto_restart"],
        reuse_conversation=cfg["reuse_conversation"],
        reuse_max_turns=cfg["reuse_max_turns"],
        inject_single_image_guard=cfg["inject_single_image_guard"],
    )


class _InflightGuard:
    """Idempotent backpressure slot guard."""

    def __init__(self) -> None:
        self._released = False

    def release(self) -> None:
        global _inflight_count
        if self._released:
            return
        self._released = True
        with _inflight_lock:
            _inflight_count = max(0, _inflight_count - 1)

    def __del__(self) -> None:
        self.release()


def _acquire_inflight_slot(worker: DoubaoWorker, cfg: dict[str, Any]) -> _InflightGuard:
    global _inflight_count
    pages = max(1, int(cfg.get("pages") or 2))
    max_inflight = max(8, pages * 4)
    q_depth = _worker_queue_depth(worker)
    with _inflight_lock:
        if max(_inflight_count, q_depth) >= max_inflight:
            raise OpenAIHTTPException(
                status_code=429,
                detail="服务当前并发排队已满（上限 %d），请稍后重试" % max_inflight,
                error_type="rate_limit_error",
                code="rate_limit_exceeded",
                headers={"Retry-After": "5"},
            )
        _inflight_count += 1
    return _InflightGuard()


def _seconds_until_midnight() -> int:
    now = dt.datetime.now()
    tomorrow = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow - now).total_seconds()))


def _sanitize_display_path(path: str | None) -> str:
    """Return a relative or env-masked path so host user absolute paths are not leaked."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        abs_here = os.path.abspath(HERE)
        abs_target = os.path.abspath(raw)
        if os.path.commonpath([abs_here, abs_target]) == abs_here:
            rel = os.path.relpath(abs_target, abs_here).replace("\\", "/")
            if rel == ".":
                return os.path.basename(abs_here) or "."
            return "./" + rel
    except ValueError:
        pass

    for env_key, token in (
        ("LOCALAPPDATA", "%LOCALAPPDATA%"),
        ("APPDATA", "%APPDATA%"),
        ("USERPROFILE", "~"),
    ):
        env_val = os.environ.get(env_key)
        if env_val:
            try:
                abs_env = os.path.abspath(env_val)
                abs_target = os.path.abspath(raw)
                if os.path.commonpath([abs_env, abs_target]) == abs_env:
                    rel = os.path.relpath(abs_target, abs_env).replace("\\", "/")
                    return token if rel == "." else f"{token}/{rel}"
            except ValueError:
                pass
    home = os.path.expanduser("~")
    if home and home != "~":
        try:
            abs_home = os.path.abspath(home)
            abs_target = os.path.abspath(raw)
            if os.path.commonpath([abs_home, abs_target]) == abs_home:
                rel = os.path.relpath(abs_target, abs_home).replace("\\", "/")
                return "~" if rel == "." else f"~/{rel}"
        except ValueError:
            pass
    base = os.path.basename(raw.rstrip("/\\"))
    return f"…/{base}" if base else ""


# --------------------------------------------------------------------------
# session & worker management


def _worker_log(msg: str) -> None:
    low = msg.lower()
    if any(w in low for w in ("异常", "失败", "crash", "error")):
        logs.warn("worker", msg)
    else:
        logs.info("worker", msg)


def _check_session_expiry_warning(sess: dict | None, path: str | None = None) -> None:
    if not sess:
        return
    info = session_info(sess, path)
    days_left = info.get("days_left")
    is_expired = info.get("is_expired")
    if is_expired is None and days_left is not None:
        is_expired = days_left <= 0
    expiring_soon = info.get("expiring_soon")
    if expiring_soon is None and days_left is not None:
        expiring_soon = 0 < days_left < 1.0

    if not info.get("has_sessionid"):
        _state["session_expired"] = True
        logs.warn("session", "警告：登录态中缺少有效 sessionid / sessionid_ss / sid_tt，请重新登录并更新 Cookie")
    elif is_expired:
        _state["session_expired"] = True
        logs.warn(
            "session",
            "警告：当前豆包登录态（%s）已过期（剩余 %s 天），请在控制台“账户”页重新提取或粘贴导入 Cookie"
            % (info.get("sessionid_masked") or "session", days_left),
        )
    elif expiring_soon:
        _state["session_expired"] = False
        logs.warn(
            "session",
            "提醒：当前豆包登录态将在 24 小时内过期（剩余 %s 天），建议尽快更新 Cookie" % days_left,
        )
    else:
        _state["session_expired"] = False


def load_or_extract_session(path: str | None = None,
                            force_refresh: bool = False) -> dict | None:
    target = path or _state.get("session_path") or app_config.SESSION_PATH
    if not force_refresh and target and os.path.isfile(target):
        try:
            with open(target, encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("host_cookies"):
                _check_session_expiry_warning(cached, target)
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
    _check_session_expiry_warning(sess, target)
    return sess


def save_session_file(session: dict, path: str | None = None) -> None:
    target = path or _state.get("session_path") or app_config.SESSION_PATH
    tmp = "%s.%d.%d.tmp" % (target, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(session, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        app_config._atomic_replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def start_worker_async(*, session: dict | None = None,
                       headless_override: bool | None = None) -> tuple[bool, str]:
    with _worker_state_lock:
        if _shutting_down:
            return False, "服务正在关闭，无法启动工作服务"
        cur_op = _state.get("worker_op")
        if cur_op is not None:
            return False, "当前正在执行操作（%s），请稍候再试" % cur_op
        existing: DoubaoWorker | None = _state.get("worker")
        if existing and existing._thread and existing._thread.is_alive():
            return True, "already_running"
        _state["worker_op"] = "starting"

    def _task() -> None:
        try:
            with _worker_op_lock:
                if _shutting_down:
                    return
                existing_w: DoubaoWorker | None = _state.get("worker")
                if existing_w and existing_w._thread and existing_w._thread.is_alive():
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
                worker = _build_worker(sess, cfg, headless=headless)
                if _shutting_down:
                    return
                _state["worker"] = worker
                _state["boot_error"] = None
                _state["pending_worker_restart"] = False
                worker.start(wait=False)
                # Sync latest runtime config inside the lock so concurrent saves are never lost.
                _sync_worker_runtime_options(worker, app_config.load())
        except Exception as exc:  # noqa: BLE001
            _state["boot_error"] = str(exc)
            logs.error("server", "启动浏览器工作线程失败: %s" % exc)
        finally:
            with _worker_state_lock:
                if _state.get("worker_op") == "starting":
                    _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-starter", daemon=True).start()
    return True, "starting"


def stop_worker_async() -> tuple[bool, str]:
    with _worker_state_lock:
        cur_op = _state.get("worker_op")
        if cur_op is not None:
            return False, "当前正在执行操作（%s），请稍候再试" % cur_op
        _state["worker_op"] = "stopping"

    def _task() -> None:
        try:
            with _worker_op_lock:
                worker: DoubaoWorker | None = _state.get("worker")
                if worker is not None:
                    logs.info("server", "正在停止浏览器工作服务…")
                    worker.stop()
                    logs.info("server", "浏览器工作服务已停止")
        except Exception as exc:  # noqa: BLE001
            logs.error("server", "停止工作服务异常: %s" % exc)
        finally:
            with _worker_state_lock:
                if _state.get("worker_op") == "stopping":
                    _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-stopper", daemon=True).start()
    return True, "stopping"


def restart_worker_async(session: dict | None = None, *,
                         allow_from_refresh: bool = False) -> tuple[bool, str]:
    with _worker_state_lock:
        if _shutting_down:
            return False, "服务正在关闭，无法重启工作服务"
        cur_op = _state.get("worker_op")
        if cur_op is not None and not (allow_from_refresh and cur_op == "refreshing"):
            return False, "当前正在执行操作（%s），请稍候再试" % cur_op
        _state["worker_op"] = "restarting"

    def _task() -> None:
        try:
            with _worker_op_lock:
                worker: DoubaoWorker | None = _state.get("worker")
                if worker is not None:
                    logs.info("server", "正在重启浏览器以应用最新状态…")
                    worker.stop()
                if _shutting_down:
                    return
                sess = session or _state.get("session")
                if not sess:
                    sess = load_or_extract_session(_state.get("session_path"))
                    _state["session"] = sess
                if not sess or not sess.get("host_cookies"):
                    _state["boot_error"] = "未检测到豆包登录态，无法启动浏览器"
                    logs.warn("server", _state["boot_error"])
                    return
                cfg = app_config.load()
                new_worker = _build_worker(sess, cfg, headless=cfg["headless"])
                if _shutting_down:
                    return
                _state["worker"] = new_worker
                _state["boot_error"] = None
                _state["pending_worker_restart"] = False
                new_worker.start(wait=False)
                # Sync latest runtime config inside the lock so concurrent saves are never lost.
                _sync_worker_runtime_options(new_worker, app_config.load())
        except Exception as exc:  # noqa: BLE001
            _state["boot_error"] = str(exc)
            logs.error("server", "重启工作服务失败: %s" % exc)
        finally:
            with _worker_state_lock:
                if _state.get("worker_op") == "restarting":
                    _state["worker_op"] = None

    threading.Thread(target=_task, name="worker-restarter", daemon=True).start()
    return True, "restarting"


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
    if not token or not hmac.compare_digest(token, expected):
        raise OpenAIHTTPException(
            status_code=401,
            detail="API Key 校验未通过，请检查 Authorization 请求头",
            error_type="authentication_error",
            code="invalid_api_key",
        )


def check_model_enabled(model_id: str) -> str:
    canonical = ALIAS_TO_CANONICAL.get(model_id, model_id)
    disabled = set(app_config.load().get("disabled_models") or [])
    if model_id in disabled or canonical in disabled:
        raise OpenAIHTTPException(
            status_code=403,
            detail="模型 %r 已在“模型目录”中停用，开启后即可调用" % model_id,
            error_type="permission_error",
            param="model",
            code="model_disabled",
        )
    return canonical


def check_cooldown() -> None:
    active, remaining_s, reason = _cooldown_is_cooling_down()
    if active:
        raise OpenAIHTTPException(
            status_code=429,
            detail="触发豆包风控保护冷却中（剩余 %.0f 秒）：%s。可在控制台“冷却与请求”页手动解除。"
                   % (remaining_s, reason or "请求过于频繁"),
            error_type="rate_limit_error",
            code="rate_limit_exceeded",
            headers={"Retry-After": str(max(1, int(remaining_s)))},
        )


def get_ready_worker() -> DoubaoWorker:
    worker: DoubaoWorker | None = _state.get("worker")
    if worker is None or worker.state == "stopped":
        detail = _state.get("boot_error") or "工作服务当前未启动，请在控制台左下角点击“启动服务”"
        raise OpenAIHTTPException(
            status_code=503, detail=detail, code="service_unavailable"
        )
    if worker.state == "starting" or not worker.is_ready:
        if worker.state == "crashed" and worker.last_error:
            raise OpenAIHTTPException(
                status_code=503,
                detail="浏览器异常退出: %s" % worker.last_error,
                code="service_unavailable",
            )
        elapsed = time.time() - (worker.started_at or time.time())
        raise OpenAIHTTPException(
            status_code=503,
            detail="STARTING: 浏览器仍在启动预热中（已用 %.0f 秒，通常需 35~75 秒），"
                   "本次未提交请求、未消耗额度，请稍后重试。" % elapsed,
            code="service_starting",
        )
    return worker


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _validate_image_url(url: str) -> str:
    """Validate https scheme, Doubao/ByteDance CDN host suffix, and public DNS resolution."""
    parsed = urlsplit((url or "").strip())
    if parsed.scheme.lower() != "https":
        raise _ImageValidationError("拒绝下载非 HTTPS 图片链接")
    if parsed.username is not None or parsed.password is not None:
        raise _ImageValidationError("图片链接包含非法认证信息")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise _ImageValidationError("图片链接缺少主机名")
    allowed = any(
        host == sfx[1:] or host.endswith(sfx)
        for sfx in _ALLOWED_IMAGE_DOMAIN_SUFFIXES
    )
    if not allowed:
        raise _ImageValidationError("图片域名不在允许的豆包/字节 CDN 白名单内: %s" % host)
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RuntimeError("无法解析图片 CDN 域名 %s: %s" % (host, exc)) from exc
    if not infos:
        raise _ImageValidationError("图片 CDN 域名无可用解析记录: %s" % host)
    for info in infos:
        ip_str = info[4][0]
        if _is_forbidden_ip(ip_str):
            raise _ImageValidationError(
                "拦截疑似 SSRF：图片域名 %s 解析到受限地址 %s" % (host, ip_str)
            )
    return parsed.geturl()


def download_image(
    url: str,
    retries: int = 3,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Download a generated image with SSRF protection, 25 MB streaming cap & magic-byte check."""
    client = _get_image_http_client()
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        if cancel_event is not None and cancel_event.is_set():
            raise _ClientDisconnectedError("图片下载已取消")
        try:
            current_url = _validate_image_url(url)
            for hop in range(MAX_IMAGE_REDIRECTS + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise _ClientDisconnectedError("图片下载已取消")
                with client.stream("GET", current_url, timeout=120.0) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        if hop >= MAX_IMAGE_REDIRECTS:
                            raise _ImageValidationError(
                                "图片下载重定向次数过多（超过 %d 次）" % MAX_IMAGE_REDIRECTS
                            )
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            raise _ImageValidationError("图片下载收到空重定向地址")
                        current_url = _validate_image_url(urljoin(current_url, loc))
                        continue
                    resp.raise_for_status()
                    cl_header = (resp.headers.get("content-length") or "").strip()
                    if cl_header:
                        try:
                            if int(cl_header) > MAX_IMAGE_BYTES:
                                raise _ImageValidationError("图片体积超过 25 MB 上限")
                        except ValueError:
                            pass
                    buf = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if cancel_event is not None and cancel_event.is_set():
                            raise _ClientDisconnectedError("图片下载已取消")
                        buf.extend(chunk)
                        if len(buf) > MAX_IMAGE_BYTES:
                            raise _ImageValidationError("图片体积超过 25 MB 上限")
                    raw = bytes(buf)
                    _detect_image_mime(raw)
                    return raw
            raise _ImageValidationError("图片下载重定向次数过多")
        except (_ClientDisconnectedError, _ImageValidationError):
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt + 1 < retries:
                delay = 0.6 * (attempt + 1)
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        raise _ClientDisconnectedError("图片下载已取消") from exc
                else:
                    time.sleep(delay)
    raise last_exc or RuntimeError("download_image failed")


class ImageRequest(BaseModel):
    prompt: str = Field(..., description="image prompt")
    model: str | None = None
    n: int = Field(default=1, ge=1, le=4)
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
    user: str | None = None
    stream_options: dict[str, Any] | None = None


_UNSUPPORTED_CONTENT_TYPES = {
    "image_url", "input_image", "image", "input_audio", "audio", "file", "input_file",
}


def _msg_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, str):
                if c.strip():
                    parts.append(c)
                continue
            if not isinstance(c, dict):
                continue
            ctype = str(c.get("type") or "").strip().lower()
            if (
                ctype in _UNSUPPORTED_CONTENT_TYPES
                or "image_url" in c
                or "input_audio" in c
            ):
                raise OpenAIHTTPException(
                    status_code=400,
                    detail="当前接口暂不支持图片/音频等多模态输入分片（type=%s），请仅发送纯文本消息"
                           % (ctype or "multimodal"),
                    error_type="invalid_request_error",
                    param="messages",
                    code="unsupported_content_type",
                )
            if ctype in ("text", "input_text", "output_text", ""):
                txt = c.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                elif isinstance(txt, dict) and isinstance(txt.get("value"), str):
                    parts.append(txt["value"])
        return "\n".join(p for p in parts if p).strip()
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


async def _run_cancellable(
    request: Request,
    cancel_ev: threading.Event,
    fn,
    *args,
    executor: ThreadPoolExecutor | None = None,
):
    """Run blocking fn in a bounded executor while polling client disconnect to trigger cancel_ev."""
    loop = asyncio.get_running_loop()
    ex = executor or _get_worker_executor()
    fut = loop.run_in_executor(ex, fn, *args)
    try:
        while True:
            if cancel_ev.is_set() or await request.is_disconnected():
                cancel_ev.set()
                raise _ClientDisconnectedError("客户端已断开连接")
            done, _ = await asyncio.wait({fut}, timeout=0.5)
            if done:
                return fut.result()
    except asyncio.CancelledError:
        cancel_ev.set()
        raise


async def _run_with_keepalive_async(
    request: Request,
    cancel_ev: threading.Event,
    coro_fn,
    short_wait: float,
    *,
    include_empty_data: bool = True,
    extra_headers: dict[str, str] | None = None,
):
    """Run async coro_fn; return JSON directly if fast, else whitespace-keepalive async stream."""
    task = asyncio.create_task(coro_fn())
    deadline = time.monotonic() + short_wait
    try:
        while not task.done():
            if await request.is_disconnected():
                cancel_ev.set()
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, _ClientDisconnectedError, Exception):
                    pass
                return Response(status_code=499)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.wait({task}, timeout=min(0.5, remaining))
    except asyncio.CancelledError:
        cancel_ev.set()
        task.cancel()
        raise

    if task.done():
        try:
            payload = task.result()
        except _ClientDisconnectedError:
            return Response(status_code=499)
        return JSONResponse(payload, headers=extra_headers)

    async def _stream():
        try:
            while not task.done():
                if await request.is_disconnected():
                    cancel_ev.set()
                    task.cancel()
                    return
                yield " "
                step_deadline = time.monotonic() + KEEPALIVE_SECONDS
                while not task.done():
                    if await request.is_disconnected():
                        cancel_ev.set()
                        task.cancel()
                        return
                    rem = step_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    await asyncio.wait({task}, timeout=min(0.5, rem))
            try:
                payload = task.result()
                yield json.dumps(payload, ensure_ascii=False)
            except (_ClientDisconnectedError, asyncio.CancelledError):
                return
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
                err_type = getattr(exc, "error_type", None) or _openai_error_type(exc.status_code)
                err_code = getattr(exc, "code", None) or _default_error_code(exc.status_code)
                err_body = _openai_error_payload(detail, err_type, param=getattr(exc, "param", None), code=err_code)
                if include_empty_data:
                    err_body["data"] = []
                yield json.dumps(err_body, ensure_ascii=False)
            except Exception as exc:  # noqa: BLE001
                logs.error("server", "保活流响应发生未预期异常: %s: %s" % (type(exc).__name__, exc))
                err_body = _openai_error_payload(
                    "服务内部错误，请查看控制台日志获取详情",
                    "server_error",
                    param=None,
                    code="internal_server_error",
                )
                if include_empty_data:
                    err_body["data"] = []
                yield json.dumps(err_body, ensure_ascii=False)
        finally:
            if not task.done():
                cancel_ev.set()
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, _ClientDisconnectedError, Exception):
                    pass

    return StreamingResponse(_stream(), media_type="application/json", headers=extra_headers)


# --------------------------------------------------------------------------
# OpenAI-compatible routes


def _model_object(mid: str, entry: dict[str, Any], now: int) -> dict[str, Any]:
    caps: dict[str, Any] = {}
    if entry["kind"] in ("image", "work"):
        caps["image_generation"] = True
    if entry["kind"] == "work":
        caps["billed_by"] = "credits"
    if entry["kind"] == "chat":
        caps["chat"] = True
    return {
        "id": mid,
        "object": "model",
        "created": now,
        "owned_by": "bytedance",
        "name": entry["description"] if entry["kind"] == "work" else entry["backend"],
        "capabilities": caps,
    }


def _is_quota_reply(reply: str) -> bool:
    low = (reply or "").lower()
    return any(w in low for w in _QUOTA_HINTS)


def _is_refusal_reply(reply: str) -> bool:
    return bool(reply) and any(w in reply for w in _REFUSAL_HINTS)


def _is_transient_empty_reply(reply: str) -> bool:
    if not reply:
        return True
    if _is_refusal_reply(reply):
        return False
    return any(w in reply for w in _TRANSIENT_EMPTY_HINTS)


def _trigger_risk_cooldown(cfg: dict[str, Any], exc: DoubaoError) -> float:
    base_cd = float(cfg.get("cooldown_seconds") or 0)
    if base_cd <= 0:
        return 0.0
    # 710022002 is a short burst rate-limit ("当前服务访问频繁"): apply a brief
    # non-escalating cooldown instead of jumping straight up the 710022004 ladder.
    if exc.code == 710022002:
        return requests_tracker.trigger_cooldown(
            min(base_cd, 30.0), str(exc), code=exc.code, escalate=False
        )
    return requests_tracker.trigger_cooldown(base_cd, str(exc), code=exc.code, escalate=True)


@app.get("/healthz")
def healthz():
    worker: DoubaoWorker | None = _state.get("worker")
    if worker is None:
        state_name = "stopped"
        ready = False
        q_depth = 0
    else:
        state_name = worker.state
        ready = bool(worker.is_ready)
        q_depth = _worker_queue_depth(worker)
    return {
        "status": "ok" if ready else state_name,
        "ready": ready,
        "version": app_config.VERSION,
        "queue_depth": q_depth,
    }


@app.get("/v1/models")
def list_models(request: Request):
    check_api_key(request)
    disabled = set(app_config.load().get("disabled_models") or [])
    data = []
    for entry in MODEL_CATALOG:
        if entry["id"] in disabled:
            continue
        all_ids = [entry["id"]] + list(entry.get("aliases") or [])
        for mid in all_ids:
            if mid in disabled:
                continue
            data.append(_model_object(mid, entry, _MODELS_CREATED_AT))
    return {"object": "list", "data": data}


@app.get("/v1/models/{model_id:path}")
def retrieve_model(model_id: str, request: Request):
    check_api_key(request)
    mid = (model_id or "").strip()
    canonical = ALIAS_TO_CANONICAL.get(mid)
    if not canonical:
        raise OpenAIHTTPException(
            status_code=404,
            detail="模型 %r 不存在" % mid,
            error_type="not_found_error",
            param="model",
            code="model_not_found",
        )
    disabled = set(app_config.load().get("disabled_models") or [])
    if mid in disabled or canonical in disabled:
        raise OpenAIHTTPException(
            status_code=404,
            detail="模型 %r 已停用" % mid,
            error_type="not_found_error",
            param="model",
            code="model_not_found",
        )
    return _model_object(mid, CATALOG_BY_ID[canonical], _MODELS_CREATED_AT)


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, request: Request):
    check_api_key(request)
    check_cooldown()
    cfg = app_config.load()
    if not (req.prompt or "").strip():
        raise OpenAIHTTPException(
            status_code=400, detail="prompt 不能为空", param="prompt", code="invalid_request"
        )
    if req.response_format not in ("b64_json", "url"):
        raise OpenAIHTTPException(
            status_code=400,
            detail="未知 response_format %r；仅支持 'b64_json' 或 'url'" % req.response_format,
            param="response_format",
            code="invalid_request",
        )
    req_n = max(1, min(4, int(req.n)))
    model_name = (req.model or cfg["default_image_model"] or "seedream-5.5").strip()
    backend = IMAGE_MODELS.get(model_name)
    use_work = model_name in WORK_MODE_ALIASES
    if backend is None and not use_work:
        raise OpenAIHTTPException(
            status_code=400,
            detail="未知生图模型 %r；可选模型: %s"
                   % (model_name, ", ".join(sorted(IMAGE_MODELS.keys() | WORK_MODE_ALIASES))),
            param="model",
            code="model_not_found",
        )
    canonical = check_model_enabled(model_name)

    disabled = set(cfg.get("disabled_models") or [])
    quota_action = cfg.get("free_quota_exhausted_action") or "fail_fast"
    work_enabled = "work" not in disabled
    quota_state = requests_tracker.free_quota_status()
    switched_to_work = False

    if not use_work and quota_state["exhausted"]:
        if quota_action == "fallback_work" and work_enabled:
            use_work = True
            backend = None
            canonical = "work"
            switched_to_work = True
            logs.info(
                "request",
                "今日免费生图额度已耗尽，按配置自动切换至 work 积分模式（原请求模型=%s）" % model_name,
            )
        elif quota_action == "fail_fast":
            raise OpenAIHTTPException(
                status_code=429,
                detail="豆包账号今日免费生图额度已用完（已快速拦截，未重复请求上游；可在控制台“冷却与请求”清除标记，或将策略改为自动切换 work 积分模式）",
                error_type="rate_limit_error",
                code="quota_exceeded",
                headers={"Retry-After": str(_seconds_until_midnight())},
            )

    effort = None
    if use_work:
        eff_name = (req.reasoning_effort or cfg["default_reasoning_effort"] or "low").lower()
        effort = WORK_EFFORT_LEVELS.get(eff_name)
        if effort is None:
            raise OpenAIHTTPException(
                status_code=400,
                detail="未知 reasoning_effort %r；可选: %s"
                       % (req.reasoning_effort, ", ".join(sorted(WORK_EFFORT_LEVELS))),
                param="reasoning_effort",
                code="invalid_request",
            )

    worker = get_ready_worker()
    inflight_guard = _acquire_inflight_slot(worker, cfg)
    forced_ratio = (cfg.get("force_image_ratio") or "").strip()
    ratio = forced_ratio if forced_ratio else size_to_ratio(req.size)
    extra_headers = {"X-Doubao-Ratio-Forced": forced_ratio} if forced_ratio else None
    req_id = uuid.uuid4().hex[:10]
    kind = "work" if use_work else "image"
    cancel_ev = threading.Event()

    async def build() -> dict:
        nonlocal use_work, backend, canonical, kind, effort
        transport_used = ""
        finished = False
        started_wall = time.time()
        base_timeout = float(cfg["image_timeout"])

        requests_tracker.start(
            req_id=req_id,
            kind=kind,
            model=canonical,
            backend=backend or "work-agent",
            ratio=ratio,
            prompt=req.prompt,
        )
        logs.info("request", "[#%s] 开始生图 model=%s%s ratio=%s prompt=%s"
                  % (req_id, canonical if switched_to_work else model_name,
                     " (免费额度耗尽自动回落)" if switched_to_work else "",
                     ratio, " ".join(req.prompt.split())[:50]))

        try:
            async def _invoke_once(*, run_work: bool, fresh: bool = False, retry: bool = False) -> dict:
                if retry:
                    elapsed = time.time() - started_wall
                    eff_timeout = max(60.0, min(base_timeout, base_timeout * 1.25 - elapsed))
                else:
                    eff_timeout = base_timeout
                if run_work:
                    eff = effort
                    if eff is None:
                        eff_key = (req.reasoning_effort or cfg["default_reasoning_effort"] or "low").lower()
                        eff = WORK_EFFORT_LEVELS.get(eff_key, 3)

                    def _call_work():
                        return worker.complete(
                            req.prompt,
                            timeout=eff_timeout,
                            ratio=ratio,
                            ratio_forced=bool(forced_ratio),
                            work=True,
                            reasoning_effort=eff,
                            n=req_n,
                            request_id=req_id,
                            user=req.user or "",
                            fresh_conversation=fresh,
                            cancel_event=cancel_ev,
                        )

                    return await _run_cancellable(request, cancel_ev, _call_work)

                def _call_free():
                    return worker.complete(
                        req.prompt,
                        timeout=eff_timeout,
                        image_model=backend,
                        ratio=ratio,
                        ratio_forced=bool(forced_ratio),
                        n=req_n,
                        request_id=req_id,
                        user=req.user or "",
                        fresh_conversation=fresh,
                        cancel_event=cancel_ev,
                    )

                return await _run_cancellable(request, cancel_ev, _call_free)

            def _handle_worker_error(exc: DoubaoError) -> None:
                nonlocal finished
                msg = str(exc)
                fail_transport = exc.transport or transport_used
                if exc.risk_control:
                    actual_cd = _trigger_risk_cooldown(cfg, exc)
                    logs.warn("request", "[#%s] 触发豆包限流/风控，已进入 %.0fs 冷却 (通道=%s): %s"
                              % (req_id, actual_cd, fail_transport or "-", msg))
                    rec = requests_tracker.finish(
                        req_id, status="rate_limited", http_status=429,
                        transport=fail_transport, error=msg,
                        kind=kind, model=canonical, backend=(backend or "work-agent"),
                    )
                    finished = True
                    usage_store.record(kind=kind, model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=429,
                        detail=msg,
                        error_type="rate_limit_error",
                        code="rate_limit_exceeded",
                        headers={"Retry-After": str(max(1, int(actual_cd or 30)))},
                    ) from exc

                if getattr(exc, "http_status", None) == 429 or getattr(exc, "code", None) == "cooldown_active":
                    _cd_active, cd_rem, _cd_reason = _cooldown_is_cooling_down()
                    logs.warn("request", "[#%s] 排队生图在冷却期内被拦截 (通道=%s): %s"
                              % (req_id, fail_transport or "-", msg))
                    rec = requests_tracker.finish(
                        req_id, status="rate_limited", http_status=429,
                        transport=fail_transport, error=msg,
                        kind=kind, model=canonical, backend=(backend or "work-agent"),
                    )
                    finished = True
                    usage_store.record(kind=kind, model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=429,
                        detail=msg,
                        error_type="rate_limit_error",
                        code="rate_limit_exceeded",
                        headers={"Retry-After": str(max(1, int(cd_rem or 30)))},
                    ) from exc

                if getattr(exc, "code", None) == "session_expired" or getattr(exc, "http_status", None) == 401:
                    _on_worker_session_expired()
                    rec = requests_tracker.finish(
                        req_id, status="error", http_status=401,
                        transport=fail_transport, error=msg,
                        kind=kind, model=canonical, backend=(backend or "work-agent"),
                    )
                    finished = True
                    usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=401,
                        detail=msg,
                        error_type="authentication_error",
                        code="session_expired",
                    ) from exc

                code_http = 504 if "TIMEOUT_MAY_HAVE_IMAGE" in msg else 502
                logs.error("request", "[#%s] 生图失败: %s" % (req_id, msg))
                rec = requests_tracker.finish(
                    req_id, status="error", http_status=code_http,
                    transport=fail_transport, error=msg,
                    kind=kind, model=canonical, backend=(backend or "work-agent"),
                )
                finished = True
                usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
                raise OpenAIHTTPException(
                    status_code=code_http,
                    detail=msg,
                    code="gateway_timeout" if code_http == 504 else "upstream_error",
                ) from exc

            try:
                result = await _invoke_once(run_work=use_work, fresh=False)
                transport_used = result.get("transport") or ""
            except DoubaoError as exc:
                _handle_worker_error(exc)

            # Empty image handling: detect free-quota exhaustion, or retry once on
            # transient glitches / any non-refusal empty reply after reusing a thread.
            if not result.get("images"):
                reply = (result.get("text") or "").strip()
                reused_ctx = bool(result.get("reused_conversation"))
                if not use_work and _is_quota_reply(reply):
                    requests_tracker.mark_free_quota_exhausted(reply)
                    if quota_action == "fallback_work" and work_enabled:
                        logs.warn(
                            "request",
                            "[#%s] 检测到今日免费生图额度已用完，自动切换至 work 积分模式重试" % req_id,
                        )
                        use_work = True
                        backend = None
                        canonical = "work"
                        kind = "work"
                        try:
                            result = await _invoke_once(run_work=True, fresh=True, retry=True)
                            transport_used = result.get("transport") or transport_used
                        except DoubaoError as exc:
                            _handle_worker_error(exc)
                elif cfg.get("retry_transient_errors", True) and (
                    _is_transient_empty_reply(reply)
                    or (reused_ctx and not _is_refusal_reply(reply) and not _is_quota_reply(reply))
                ):
                    reason_tag = "复用对话上下文串戏" if (reused_ctx and not _is_transient_empty_reply(reply)) else "临时故障/上下文异常"
                    logs.warn(
                        "request",
                        "[#%s] 豆包未返回图片（%s：%s），已重置会话自动重试 1 次"
                        % (req_id, reason_tag, (reply[:80] or "(空)")),
                    )
                    try:
                        result = await _invoke_once(run_work=use_work, fresh=True, retry=True)
                        transport_used = result.get("transport") or transport_used
                    except DoubaoError as exc:
                        _handle_worker_error(exc)

            upstream_total = len(result["images"])
            images = result["images"][:req_n]
            if upstream_total > len(images):
                logs.warn(
                    "request",
                    "[#%s] 注意：豆包上游本次实际生成了 %d 张图，已按 n=%d 截断返回（多出的 %d 张已消耗上游额度）"
                    % (req_id, upstream_total, len(images), upstream_total - len(images)),
                )
            if not images:
                reply = (result.get("text") or "").strip()
                if not use_work and _is_quota_reply(reply):
                    requests_tracker.mark_free_quota_exhausted(reply)
                    err_msg = "豆包账号今日免费生图额度已用完（可改用 model=\"work\" 积分模式）: %s" % (reply[:200] or "无详情")
                    logs.warn("request", "[#%s] %s" % (req_id, err_msg))
                    rec = requests_tracker.finish(
                        req_id, status="rate_limited", http_status=429,
                        transport=transport_used, error=err_msg,
                        kind=kind, model=canonical, backend=(backend or "work-agent"),
                    )
                    finished = True
                    usage_store.record(kind=kind, model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=429,
                        detail=err_msg,
                        error_type="rate_limit_error",
                        code="quota_exceeded",
                        headers={"Retry-After": str(_seconds_until_midnight())},
                    )
                err_msg = "豆包未返回图片（可能被当成普通对话或审核拒画），回复内容: %s" % (reply[:260] or "(空)")
                logs.warn("request", "[#%s] %s" % (req_id, err_msg))
                rec = requests_tracker.finish(
                    req_id, status="error", http_status=502,
                    transport=transport_used, error=err_msg,
                    kind=kind, model=canonical, backend=(backend or "work-agent"),
                )
                finished = True
                usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
                raise OpenAIHTTPException(status_code=502, detail=err_msg, code="upstream_error")

            data: list[dict[str, Any]] = []
            if req.response_format == "url":
                for img in images:
                    data.append({"url": img["url"], "revised_prompt": req.prompt})
            else:
                async def _download_one(img: dict[str, Any]) -> dict[str, Any]:
                    raw = await _run_cancellable(
                        request,
                        cancel_ev,
                        download_image,
                        img["url"],
                        3,
                        cancel_ev,
                        executor=_get_img_download_executor(),
                    )
                    return {
                        "b64_json": base64.b64encode(raw).decode("ascii"),
                        "mime_type": _detect_image_mime(raw),
                        "revised_prompt": req.prompt,
                    }

                try:
                    if len(images) == 1:
                        data = [await _download_one(images[0])]
                    else:
                        data = list(await asyncio.gather(*(_download_one(img) for img in images)))
                except (_ClientDisconnectedError, asyncio.CancelledError):
                    cancel_ev.set()
                    raise
                except Exception as exc:
                    cancel_ev.set()
                    err_msg = "下载生成图片失败: %s" % exc
                    logs.error("request", "[#%s] %s" % (req_id, err_msg))
                    rec = requests_tracker.finish(
                        req_id, status="error", http_status=502,
                        transport=transport_used, error=err_msg,
                        kind=kind, model=canonical, backend=(backend or "work-agent"),
                    )
                    finished = True
                    usage_store.record(kind=kind, model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=502, detail=err_msg, code="upstream_error"
                    ) from exc

            credits = float(cfg["work_credit_per_image"]) * max(1, len(data)) if use_work else 0.0
            rec = requests_tracker.finish(
                req_id,
                status="ok",
                http_status=200,
                transport=transport_used,
                images_count=len(data),
                credits_est=credits,
                kind=kind,
                model=canonical,
                backend=(backend or "work-agent"),
            )
            finished = True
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
            return {
                "created": int(time.time()),
                "data": data,
                "model": canonical if use_work else model_name,
                "backend": backend or "work-agent",
                "ratio": ratio,
            }
        except (_ClientDisconnectedError, asyncio.CancelledError):
            cancel_ev.set()
            if not finished:
                rec = requests_tracker.finish(
                    req_id, status="cancelled", http_status=499,
                    transport=transport_used, error="客户端提前断开连接",
                    kind=kind, model=canonical, backend=(backend or "work-agent"),
                )
                finished = True
                usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
                logs.info("request", "[#%s] 客户端断开生图连接，已中止并清理任务" % req_id)
            raise
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            if not finished:
                msg = "%s: %s" % (type(exc).__name__, exc)
                rec = requests_tracker.finish(
                    req_id, status="error", http_status=500,
                    transport=transport_used, error=msg,
                    kind=kind, model=canonical, backend=(backend or "work-agent"),
                )
                finished = True
                usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
                logs.error("request", "[#%s] 生图发生未预期异常: %s" % (req_id, msg))
            raise OpenAIHTTPException(
                status_code=500,
                detail="服务内部错误，请查看控制台日志获取详情",
                code="internal_server_error",
            ) from exc
        finally:
            cancel_ev.set()
            if not finished:
                rec = requests_tracker.finish(
                    req_id, status="error", http_status=500,
                    transport=transport_used, error="请求异常中断",
                    kind=kind, model=canonical, backend=(backend or "work-agent"),
                )
                usage_store.record(kind=kind, model=canonical, ok=False, duration_s=rec["duration_s"])
            inflight_guard.release()

    if cfg.get("keepalive_whitespace", False):
        return await _run_with_keepalive_async(
            request, cancel_ev, build, IMAGE_SHORT_WAIT,
            include_empty_data=True, extra_headers=extra_headers,
        )
    try:
        return JSONResponse(await build(), headers=extra_headers)
    except _ClientDisconnectedError:
        return Response(status_code=499)


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, request: Request):
    check_api_key(request)
    check_cooldown()
    model_name = (req.model or "doubao").strip()
    if model_name in IMAGE_MODELS or model_name in WORK_MODE_ALIASES:
        raise OpenAIHTTPException(
            status_code=400,
            detail="模型 %r 属于生图模型，请改用 POST /v1/images/generations 接口调用" % model_name,
            param="model",
            code="invalid_model",
        )
    if model_name not in TEXT_MODELS:
        raise OpenAIHTTPException(
            status_code=404,
            detail="未知对话模型 %r；可选对话模型: %s" % (model_name, ", ".join(sorted(TEXT_MODELS))),
            error_type="not_found_error",
            param="model",
            code="model_not_found",
        )
    canonical = check_model_enabled(model_name)
    prompt = messages_to_prompt(req.messages)
    if not prompt:
        raise OpenAIHTTPException(
            status_code=400, detail="messages 中没有可用的文本内容", param="messages", code="invalid_request"
        )
    worker = get_ready_worker()
    cfg = app_config.load()
    inflight_guard = _acquire_inflight_slot(worker, cfg)

    req_id = uuid.uuid4().hex[:10]
    model_item_key = TEXT_MODEL_KEYS.get(model_name, TEXT_MODEL_KEYS.get(canonical, "0"))
    backend_name = TEXT_MODELS.get(model_name, "Doubao")
    logs.info("request", "[#%s] 开始对话 model=%s stream=%s" % (req_id, model_name, req.stream))

    if req.stream:
        return await _stream_chat_completion(
            request, worker, req, canonical, backend_name, prompt, req_id, cfg,
            model_item_key, inflight_guard,
        )

    cancel_ev = threading.Event()

    async def build() -> dict:
        finished = False
        transport_used = ""
        requests_tracker.start(
            req_id=req_id,
            kind="chat",
            model=canonical,
            backend=backend_name,
            prompt=prompt,
        )
        try:
            def _call_chat():
                return worker.complete(
                    prompt,
                    timeout=float(cfg["chat_timeout"]),
                    model_item_key=model_item_key,
                    user=req.user or "",
                    request_id=req_id,
                    cancel_event=cancel_ev,
                )

            try:
                result = await _run_cancellable(request, cancel_ev, _call_chat)
            except DoubaoError as exc:
                msg = str(exc)
                fail_transport = exc.transport
                if exc.risk_control:
                    actual_cd = _trigger_risk_cooldown(cfg, exc)
                    logs.warn("request", "[#%s] 触发豆包限流/风控，已进入 %.0fs 冷却 (通道=%s): %s"
                              % (req_id, actual_cd, fail_transport or "-", msg))
                    rec = requests_tracker.finish(req_id, status="rate_limited",
                                                  http_status=429,
                                                  transport=fail_transport, error=msg)
                    finished = True
                    usage_store.record(kind="chat", model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=429,
                        detail=msg,
                        error_type="rate_limit_error",
                        code="rate_limit_exceeded",
                        headers={"Retry-After": str(max(1, int(actual_cd or 30)))},
                    ) from exc
                if getattr(exc, "http_status", None) == 429 or getattr(exc, "code", None) == "cooldown_active":
                    _cd_active, cd_rem, _cd_reason = _cooldown_is_cooling_down()
                    logs.warn("request", "[#%s] 排队对话在冷却期内被拦截 (通道=%s): %s"
                              % (req_id, fail_transport or "-", msg))
                    rec = requests_tracker.finish(req_id, status="rate_limited",
                                                  http_status=429,
                                                  transport=fail_transport, error=msg)
                    finished = True
                    usage_store.record(kind="chat", model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=429,
                        detail=msg,
                        error_type="rate_limit_error",
                        code="rate_limit_exceeded",
                        headers={"Retry-After": str(max(1, int(cd_rem or 30)))},
                    ) from exc
                if getattr(exc, "code", None) == "session_expired" or getattr(exc, "http_status", None) == 401:
                    _on_worker_session_expired()
                    rec = requests_tracker.finish(req_id, status="error",
                                                  http_status=401,
                                                  transport=fail_transport, error=msg)
                    finished = True
                    usage_store.record(kind="chat", model=canonical, ok=False,
                                       duration_s=rec["duration_s"])
                    raise OpenAIHTTPException(
                        status_code=401,
                        detail=msg,
                        error_type="authentication_error",
                        code="session_expired",
                    ) from exc
                rec = requests_tracker.finish(req_id, status="error", http_status=502,
                                              transport=fail_transport, error=msg)
                finished = True
                usage_store.record(kind="chat", model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                logs.error("request", "[#%s] 对话失败: %s" % (req_id, msg))
                raise OpenAIHTTPException(status_code=502, detail=msg, code="upstream_error") from exc

            text = result.get("text") or ""
            images = result.get("images") or []
            transport_used = result.get("transport") or ""
            content: str = text
            if images:
                md_imgs = "\n".join("![](%s)" % img["url"] for img in images)
                content = ("%s\n\n%s" % (text, md_imgs)).strip() if text else md_imgs

            rec = requests_tracker.finish(
                req_id, status="ok", http_status=200,
                transport=transport_used, images_count=len(images),
            )
            finished = True
            usage_store.record(kind="chat", model=canonical, ok=True,
                               duration_s=rec["duration_s"], images_count=len(images))
            logs.info("request", "[#%s] 对话完成 (%.1fs, 通道=%s)"
                      % (req_id, rec["duration_s"], transport_used or "-"))

            p_tok = _estimate_tokens(prompt)
            c_tok = _estimate_tokens(content)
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
                "usage": {
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "total_tokens": p_tok + c_tok,
                },
            }
        except (_ClientDisconnectedError, asyncio.CancelledError):
            cancel_ev.set()
            if not finished:
                rec = requests_tracker.finish(req_id, status="cancelled", http_status=499,
                                              transport=transport_used, error="客户端提前断开连接")
                finished = True
                usage_store.record(kind="chat", model=canonical, ok=False,
                                   duration_s=rec["duration_s"])
                logs.info("request", "[#%s] 客户端断开对话连接，已中止并清理任务" % req_id)
            raise
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            if not finished:
                msg = "%s: %s" % (type(exc).__name__, exc)
                rec = requests_tracker.finish(req_id, status="error", http_status=500,
                                              transport=transport_used, error=msg)
                finished = True
                usage_store.record(kind="chat", model=canonical, ok=False, duration_s=rec["duration_s"])
                logs.error("request", "[#%s] 对话发生未预期异常: %s" % (req_id, msg))
            raise OpenAIHTTPException(
                status_code=500,
                detail="服务内部错误，请查看控制台日志获取详情",
                code="internal_server_error",
            ) from exc
        finally:
            cancel_ev.set()
            if not finished:
                rec = requests_tracker.finish(req_id, status="error", http_status=500,
                                              transport=transport_used, error="对话异常中断")
                usage_store.record(kind="chat", model=canonical, ok=False, duration_s=rec["duration_s"])
            inflight_guard.release()

    if cfg.get("keepalive_whitespace", False):
        return await _run_with_keepalive_async(
            request, cancel_ev, build, CHAT_SHORT_WAIT, include_empty_data=False
        )
    try:
        return JSONResponse(await build())
    except _ClientDisconnectedError:
        return Response(status_code=499)


class _StreamCleanupFinalizer:
    """Ensures cancel_event and inflight slot are released even if Starlette aborts before iterating sse()."""

    def __init__(self, cancel_event: threading.Event, inflight_guard: _InflightGuard) -> None:
        self._cancel = cancel_event
        self._guard = inflight_guard
        self._done = False

    def close(self) -> None:
        if self._done:
            return
        self._done = True
        self._cancel.set()
        self._guard.release()

    def __del__(self) -> None:
        self.close()


async def _stream_chat_completion(
    request: Request,
    worker: DoubaoWorker,
    req: ChatRequest,
    canonical: str,
    backend_name: str,
    prompt: str,
    req_id: str,
    cfg: dict,
    model_item_key: str,
    inflight_guard: _InflightGuard,
) -> Response:
    emitted_any = {"flag": False}
    cancel_event = threading.Event()
    include_usage = bool((req.stream_options or {}).get("include_usage"))
    req_started_wall = time.time()
    loop = asyncio.get_running_loop()
    aq: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def _push(kind: str, payload: Any) -> None:
        try:
            loop.call_soon_threadsafe(aq.put_nowait, (kind, payload))
        except RuntimeError:
            pass

    def on_delta(piece: str) -> None:
        if cancel_event.is_set() or not piece:
            return
        emitted_any["flag"] = True
        _push("delta", piece)

    def runner() -> None:
        try:
            res = worker.complete(
                prompt,
                timeout=float(cfg["chat_timeout"]),
                model_item_key=model_item_key,
                on_delta=on_delta,
                request_id=req_id,
                user=req.user or "",
                cancel_event=cancel_event,
            )
            _push("done", res)
        except Exception as exc:  # noqa: BLE001
            _push("error", exc)

    loop.run_in_executor(_get_worker_executor(), runner)

    # Wait for upstream to actually enter generation (first delta or done) before
    # committing HTTP 200 SSE headers, so pre-generation failures return real HTTP 429/502/401.
    first_event: tuple[str, Any] | None = None
    try:
        while first_event is None:
            if await request.is_disconnected():
                cancel_event.set()
                inflight_guard.release()
                dur = max(0.0, round(time.time() - req_started_wall, 2))
                requests_tracker.start(
                    req_id=req_id, kind="chat", model=canonical,
                    backend=backend_name, prompt=prompt,
                )
                requests_tracker.finish(
                    req_id, status="cancelled", http_status=499,
                    error="客户端在流式响应开始前断开连接",
                )
                usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
                logs.info("request", "[#%s] 客户端在流式响应开始前断开，已中止任务" % req_id)
                return Response(status_code=499)
            try:
                first_event = await asyncio.wait_for(aq.get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
    except asyncio.CancelledError:
        cancel_event.set()
        inflight_guard.release()
        raise

    first_kind, first_payload = first_event
    if first_kind == "error":
        cancel_event.set()
        inflight_guard.release()
        exc = first_payload
        dur = max(0.0, round(time.time() - req_started_wall, 2))
        fail_transport = exc.transport if isinstance(exc, DoubaoError) else ""
        requests_tracker.start(
            req_id=req_id, kind="chat", model=canonical,
            backend=backend_name, prompt=prompt,
        )
        if isinstance(exc, DoubaoError) and exc.risk_control:
            msg = str(exc)
            actual_cd = _trigger_risk_cooldown(cfg, exc)
            logs.warn("request", "[#%s] 流式对话触发限流/风控，已进入 %.0fs 冷却 (通道=%s): %s"
                      % (req_id, actual_cd, fail_transport or "-", msg))
            requests_tracker.finish(
                req_id, status="rate_limited", http_status=429,
                transport=fail_transport, error=msg,
            )
            usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
            raise OpenAIHTTPException(
                status_code=429,
                detail=msg,
                error_type="rate_limit_error",
                code="rate_limit_exceeded",
                headers={"Retry-After": str(max(1, int(actual_cd or 30)))},
            ) from exc
        if isinstance(exc, DoubaoError) and (
            getattr(exc, "http_status", None) == 429
            or getattr(exc, "code", None) == "cooldown_active"
        ):
            msg = str(exc)
            _cd_active, cd_rem, _cd_reason = _cooldown_is_cooling_down()
            logs.warn("request", "[#%s] 流式排队对话在冷却期内被拦截 (通道=%s): %s"
                      % (req_id, fail_transport or "-", msg))
            requests_tracker.finish(
                req_id, status="rate_limited", http_status=429,
                transport=fail_transport, error=msg,
            )
            usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
            raise OpenAIHTTPException(
                status_code=429,
                detail=msg,
                error_type="rate_limit_error",
                code="rate_limit_exceeded",
                headers={"Retry-After": str(max(1, int(cd_rem or 30)))},
            ) from exc
        if isinstance(exc, DoubaoError) and (
            getattr(exc, "code", None) == "session_expired"
            or getattr(exc, "http_status", None) == 401
        ):
            msg = str(exc)
            _on_worker_session_expired()
            requests_tracker.finish(
                req_id, status="error", http_status=401,
                transport=fail_transport, error=msg,
            )
            usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
            raise OpenAIHTTPException(
                status_code=401,
                detail=msg,
                error_type="authentication_error",
                code="session_expired",
            ) from exc
        if isinstance(exc, DoubaoError):
            msg = str(exc)
            requests_tracker.finish(
                req_id, status="error", http_status=502,
                transport=fail_transport, error=msg,
            )
            usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
            logs.error("request", "[#%s] 流式对话失败: %s" % (req_id, msg))
            raise OpenAIHTTPException(
                status_code=502, detail=msg, code="upstream_error"
            ) from exc
        raw_err = "%s: %s" % (type(exc).__name__, exc)
        requests_tracker.finish(
            req_id, status="error", http_status=500,
            transport=fail_transport, error=raw_err,
        )
        usage_store.record(kind="chat", model=canonical, ok=False, duration_s=dur)
        logs.error("request", "[#%s] 流式对话发生未预期异常: %s" % (req_id, raw_err))
        raise OpenAIHTTPException(
            status_code=500,
            detail="服务内部错误，请查看控制台日志获取详情",
            code="internal_server_error",
        ) from exc

    finalizer = _StreamCleanupFinalizer(cancel_event, inflight_guard)

    async def sse():
        # Register active request only once the SSE generator actually begins executing,
        # preventing permanent _active leaks if the client disconnects before streaming starts.
        requests_tracker.start(
            req_id=req_id,
            kind="chat",
            model=canonical,
            backend=backend_name,
            prompt=prompt,
        )
        created = int(time.time())
        cid = "chatcmpl-" + req_id
        finished = False
        collected_chars: list[str] = []
        last_activity = time.monotonic()
        pending_event: tuple[str, Any] | None = (first_kind, first_payload)

        try:
            # Initial role chunk with explicit empty content string (OpenAI SSE convention)
            first = {
                "id": cid, "object": "chat.completion.chunk", "created": created,
                "model": req.model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
            }
            yield "data: %s\n\n" % json.dumps(first, ensure_ascii=False)

            while True:
                if await request.is_disconnected():
                    break
                if pending_event is not None:
                    kind, payload = pending_event
                    pending_event = None
                else:
                    try:
                        kind, payload = await asyncio.wait_for(aq.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        if time.monotonic() - last_activity >= KEEPALIVE_SECONDS:
                            last_activity = time.monotonic()
                            yield ": keepalive\n\n"
                        continue

                last_activity = time.monotonic()
                if kind == "delta":
                    collected_chars.append(payload)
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
                        collected_chars.append(text)
                        chunk = {
                            "id": cid, "object": "chat.completion.chunk", "created": created,
                            "model": req.model,
                            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                        }
                        yield "data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)
                    if images:
                        md_imgs = "\n" + "\n".join("![](%s)" % img["url"] for img in images)
                        collected_chars.append(md_imgs)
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
                    if include_usage:
                        p_tok = _estimate_tokens(prompt)
                        c_tok = _estimate_tokens("".join(collected_chars) or text)
                        usage_chunk = {
                            "id": cid, "object": "chat.completion.chunk", "created": created,
                            "model": req.model, "choices": [],
                            "usage": {
                                "prompt_tokens": p_tok,
                                "completion_tokens": c_tok,
                                "total_tokens": p_tok + c_tok,
                            },
                        }
                        yield "data: %s\n\n" % json.dumps(usage_chunk, ensure_ascii=False)
                    yield "data: [DONE]\n\n"
                    rec = requests_tracker.finish(
                        req_id, status="ok", http_status=200,
                        transport=transport_used, images_count=len(images),
                    )
                    finished = True
                    wall_dur = max(rec["duration_s"], round(time.time() - req_started_wall, 2))
                    usage_store.record(kind="chat", model=canonical, ok=True,
                                       duration_s=wall_dur, images_count=len(images))
                    logs.info("request", "[#%s] 流式对话完成 (%.1fs)" % (req_id, wall_dur))
                    break
                elif kind == "error":
                    exc = payload
                    fail_transport = exc.transport if isinstance(exc, DoubaoError) else ""
                    if isinstance(exc, DoubaoError) and exc.risk_control:
                        msg = str(exc)
                        actual_cd = _trigger_risk_cooldown(cfg, exc)
                        logs.warn("request", "[#%s] 流式对话触发限流/风控，已进入 %.0fs 冷却 (通道=%s): %s"
                                  % (req_id, actual_cd, fail_transport or "-", msg))
                        rec = requests_tracker.finish(req_id, status="rate_limited",
                                                      http_status=429,
                                                      transport=fail_transport, error=msg)
                        err_ev = _openai_error_payload(msg, "rate_limit_error", code="rate_limit_exceeded")
                    elif isinstance(exc, DoubaoError):
                        msg = str(exc)
                        if getattr(exc, "http_status", None) == 429 or getattr(exc, "code", None) == "cooldown_active":
                            rec = requests_tracker.finish(req_id, status="rate_limited",
                                                          http_status=429,
                                                          transport=fail_transport, error=msg)
                            err_ev = _openai_error_payload(msg, "rate_limit_error", code="rate_limit_exceeded")
                        elif getattr(exc, "code", None) == "session_expired" or getattr(exc, "http_status", None) == 401:
                            _on_worker_session_expired()
                            rec = requests_tracker.finish(req_id, status="error",
                                                          http_status=401,
                                                          transport=fail_transport, error=msg)
                            err_ev = _openai_error_payload(msg, "authentication_error", code="session_expired")
                        else:
                            rec = requests_tracker.finish(req_id, status="error",
                                                          http_status=502,
                                                          transport=fail_transport, error=msg)
                            err_ev = _openai_error_payload(msg, "server_error", code="upstream_error")
                    else:
                        raw_err = "%s: %s" % (type(exc).__name__, exc)
                        rec = requests_tracker.finish(req_id, status="error",
                                                      http_status=500,
                                                      transport=fail_transport, error=raw_err)
                        err_ev = _openai_error_payload(
                            "服务内部错误，请查看控制台日志获取详情",
                            "server_error",
                            code="internal_server_error",
                        )
                    finished = True
                    wall_dur = max(rec["duration_s"], round(time.time() - req_started_wall, 2))
                    usage_store.record(kind="chat", model=canonical, ok=False, duration_s=wall_dur)
                    logs.error("request", "[#%s] 流式对话失败: %s" % (req_id, exc))
                    yield "data: %s\n\n" % json.dumps(err_ev, ensure_ascii=False)
                    yield "data: [DONE]\n\n"
                    break
        finally:
            finalizer.close()
            if not finished:
                rec = requests_tracker.finish(
                    req_id, status="cancelled", http_status=499,
                    error="客户端提前断开流式连接",
                )
                wall_dur = max(rec["duration_s"], round(time.time() - req_started_wall, 2))
                usage_store.record(kind="chat", model=canonical, ok=False, duration_s=wall_dur)
                logs.info("request", "[#%s] 客户端断开流式连接，已中止并清理任务" % req_id)

    return StreamingResponse(
        sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.exception_handler(RequestValidationError)
def validation_exception_handler(request: Request, exc: RequestValidationError):
    errs = exc.errors() or []
    param: str | None = None
    msg = "请求参数格式无效"
    if errs:
        first = errs[0]
        loc = [str(x) for x in (first.get("loc") or ()) if str(x) != "body"]
        param = ".".join(loc) if loc else None
        raw_msg = str(first.get("msg") or "invalid value")
        msg = f"参数 {param} 无效: {raw_msg}" if param else f"请求参数无效: {raw_msg}"
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=400,
            content=_openai_error_payload(
                msg, "invalid_request_error", param=param, code="invalid_request"
            ),
        )
    return JSONResponse(status_code=400, content={"detail": msg})


@app.exception_handler(HTTPException)
def http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    headers = exc.headers or None
    if request.url.path.startswith("/v1/"):
        err_type = getattr(exc, "error_type", None) or _openai_error_type(exc.status_code)
        err_param = getattr(exc, "param", None)
        err_code = getattr(exc, "code", None)
        if err_code is None:
            err_code = _default_error_code(exc.status_code)
        elif not isinstance(err_code, str):
            err_code = str(err_code)
        return JSONResponse(
            status_code=exc.status_code,
            content=_openai_error_payload(detail, err_type, param=err_param, code=err_code),
            headers=headers,
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": detail}, headers=headers)


@app.exception_handler(DoubaoError)
def doubao_error_handler(request: Request, exc: DoubaoError):
    status_code = int(getattr(exc, "http_status", 502) or 502)
    if not (400 <= status_code <= 599):
        status_code = 502
    code_str = str(exc.code) if exc.code is not None else "upstream_error"
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=status_code,
            content=_openai_error_payload(
                str(exc), _openai_error_type(status_code), param=None, code=code_str
            ),
        )
    return JSONResponse(status_code=status_code, content={"detail": str(exc)})


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception):
    logs.error(
        "server",
        "未处理的服务端异常 (%s %s): %s: %s"
        % (request.method, request.url.path, type(exc).__name__, exc),
    )
    msg = "服务内部错误，请查看控制台日志获取详情"
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=500,
            content=_openai_error_payload(
                msg, "server_error", param=None, code="internal_server_error"
            ),
        )
    return JSONResponse(status_code=500, content={"detail": msg})


# --------------------------------------------------------------------------
# Admin Console Routes (/api/admin/*)


def _listen_info() -> dict[str, Any]:
    host = str(_state["listen_host"] or "127.0.0.1").strip().strip("[]")
    port = _state["listen_port"]
    if host == "0.0.0.0":
        connect_host = "127.0.0.1"
    elif host == "::":
        connect_host = "[::1]"
    elif ":" in host:
        connect_host = "[%s]" % host
    else:
        connect_host = host
    return {
        "host": host,
        "port": port,
        "base_url": "http://%s:%d" % (connect_host, port),
        "v1_url": "http://%s:%d/v1" % (connect_host, port),
    }


def _static_asset_ver(filename: str) -> str:
    path = os.path.join(app_config.STATIC_DIR, filename)
    try:
        return str(int(os.path.getmtime(path)))
    except OSError:
        return app_config.VERSION


@app.get("/")
def index_page():
    sec_headers = {
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
    }
    html_path = os.path.join(app_config.STATIC_DIR, "index.html")
    if os.path.isfile(html_path):
        try:
            with open(html_path, encoding="utf-8") as f:
                html = f.read()
            css_ver = _static_asset_ver("styles.css")
            js_ver = _static_asset_ver("app.js")
            html = re.sub(
                r'(/static/styles\.css)(?:\?[^"\']*)?',
                r"\1?v=" + css_ver,
                html,
            )
            html = re.sub(
                r'(/static/app\.js)(?:\?[^"\']*)?',
                r"\1?v=" + js_ver,
                html,
            )
            return HTMLResponse(content=html, headers=sec_headers)
        except OSError:
            pass
    return HTMLResponse(
        "<h3>Doubao2API 服务正在运行，未找到 static/index.html</h3>",
        headers=sec_headers,
    )


@app.get("/api/admin/auth/status")
def admin_auth_status(request: Request):
    cfg = app_config.load()
    is_local = _is_loopback_client(request)
    has_pwd = bool((cfg.get("admin_password") or "").strip())
    return {
        "local": is_local,
        "auth_required": (not is_local),
        "has_admin_password": has_pwd,
        "can_use_api_key": False,
        "remote_admin_allowed": has_pwd,
    }


@app.get("/api/admin/overview")
def admin_overview():
    _reap_stale_active()
    worker: DoubaoWorker | None = _state.get("worker")
    cfg = app_config.load()
    w_snap = worker.status_snapshot() if worker else {
        "state": "stopped", "ready": False, "tabs_open": 0,
        "tabs_target": cfg["pages"], "tabs_busy": 0,
        "transport": cfg["transport"],
        "fetch_bypass_remaining_s": int(_cooldown_fetch_blocked_remaining()),
        "queue_depth": 0, "has_identity": False, "uptime_s": 0,
        "last_error": _state.get("boot_error"), "crash_count": 0,
        "restart_count": 0, "slots": [],
    }
    usage = usage_store.summary(days=7)
    req_snap = requests_tracker.snapshot(limit_recent=10)
    return {
        "version": app_config.VERSION,
        "listen": _listen_info(),
        "server_started_at": _state["server_started_at"],
        "server_uptime_s": int(time.time() - _state["server_started_at"]),
        "boot_error": _state.get("boot_error"),
        "worker_op": _state.get("worker_op"),
        "pending_worker_restart": bool(_state.get("pending_worker_restart")),
        "pending_app_restart": bool(_state.get("pending_app_restart")),
        "meta": {
            "version": app_config.VERSION,
            "repo_url": _github_repo_url(),
            "max_image_n": 4,
            "supported_ratios": ["auto"] + [label for _, label in _RATIO_TABLE],
            "effort_levels": list(WORK_EFFORT_LEVELS.keys()),
        },
        "worker": w_snap,
        "account": session_info(_state.get("session"), _state.get("session_path")),
        "cooldown": req_snap["cooldown"],
        "free_quota": req_snap["free_quota"],
        "active_requests": req_snap["active"],
        "usage_today": usage["today"],
        "usage_totals": usage["totals"],
        "success_rate": usage["success_rate"],
        "avg_latency_s": usage["avg_latency_s"],
        "config": _public_config(cfg, mask_api_key=True),
    }


@app.get("/api/admin/logs")
def admin_logs(since_seq: int = 0, level: str = "", source: str = "",
               q: str = "", limit: int = 300):
    return logs.query(since_seq=since_seq, level=level, source=source, q=q, limit=limit)


class _LogStreamSlot:
    """Idempotent concurrency slot for /api/admin/logs/stream."""

    def __init__(self) -> None:
        self._released = False

    def release(self) -> None:
        global _active_log_streams
        if self._released:
            return
        self._released = True
        with _log_streams_lock:
            _active_log_streams = max(0, _active_log_streams - 1)

    def __del__(self) -> None:
        self.release()


def _acquire_log_stream_slot() -> _LogStreamSlot:
    global _active_log_streams
    with _log_streams_lock:
        if _active_log_streams >= MAX_LOG_STREAMS:
            raise HTTPException(
                status_code=429,
                detail="实时日志流并发连接数已达上限（%d），请关闭多余标签页后重试" % MAX_LOG_STREAMS,
            )
        _active_log_streams += 1
    return _LogStreamSlot()


@app.get("/api/admin/logs/stream")
async def admin_logs_stream(request: Request, since_seq: int = 0):
    """Real-time async SSE stream using asyncio.Queue subscription (no threadpool pinning)."""
    slot = _acquire_log_stream_slot()

    async def _gen():
        cursor = max(0, int(since_seq))
        last_ping = time.monotonic()
        subscribe_fn = getattr(logs, "subscribe", None)
        unsubscribe_fn = getattr(logs, "unsubscribe", None)
        sub = None
        try:
            if callable(subscribe_fn) and callable(unsubscribe_fn):
                loop = asyncio.get_running_loop()
                aq: asyncio.Queue[Any] = asyncio.Queue(maxsize=256)
                sub = subscribe_fn(loop, aq)
                try:
                    # Query backlog AFTER subscribing so no entries emitted in between are lost.
                    backlog = logs.query(since_seq=cursor, limit=500)
                    entries = backlog.get("entries") or []
                    reset = bool(backlog.get("reset"))
                    if entries or reset:
                        cursor = max(cursor if not reset else 0, int(backlog.get("latest_seq") or 0))
                        last_ping = time.monotonic()
                        yield "data: %s\n\n" % json.dumps(
                            {"entries": entries, "latest_seq": cursor, "reset": reset},
                            ensure_ascii=False,
                        )
                    else:
                        cursor = max(cursor, int(backlog.get("latest_seq") or 0))

                    while not logs.closed:
                        if await request.is_disconnected():
                            break
                        try:
                            item = await asyncio.wait_for(aq.get(), timeout=1.0)
                        except asyncio.TimeoutError:
                            if logs.closed or await request.is_disconnected():
                                break
                            if time.monotonic() - last_ping >= 15.0:
                                last_ping = time.monotonic()
                                yield ": ping\n\n"
                            continue

                        if item is None:
                            break
                        batch: list[dict[str, Any]] = []
                        if isinstance(item, dict) and int(item.get("seq") or 0) > cursor:
                            batch.append(item)
                        while len(batch) < 100:
                            try:
                                extra = aq.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                            if extra is None:
                                break
                            if isinstance(extra, dict) and int(extra.get("seq") or 0) > cursor:
                                batch.append(extra)
                        if batch:
                            cursor = max(cursor, int(batch[-1].get("seq") or 0))
                            last_ping = time.monotonic()
                            yield "data: %s\n\n" % json.dumps(
                                {"entries": batch, "latest_seq": cursor, "reset": False},
                                ensure_ascii=False,
                            )
                finally:
                    if sub is not None:
                        try:
                            unsubscribe_fn(sub)
                        except Exception:
                            pass
            else:
                # Fallback for pre-merge telemetry.LogHub without subscribe().
                while not logs.closed:
                    if await request.is_disconnected():
                        break
                    latest = logs.latest_seq
                    reset = cursor > latest
                    if reset:
                        cursor = 0
                    items = await asyncio.to_thread(logs.wait_for_new, cursor, 1.0)
                    if logs.closed or await request.is_disconnected():
                        break
                    if items:
                        cursor = items[-1]["seq"]
                        last_ping = time.monotonic()
                        yield "data: %s\n\n" % json.dumps(
                            {"entries": items, "latest_seq": cursor, "reset": reset},
                            ensure_ascii=False,
                        )
                    elif time.monotonic() - last_ping >= 15.0:
                        last_ping = time.monotonic()
                        yield ": ping\n\n"
        finally:
            slot.release()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/admin/logs/clear")
def admin_logs_clear():
    logs.info("server", "已清空控制台内存日志")
    cleared_seq = logs.clear()
    latest_seq = cleared_seq if isinstance(cleared_seq, int) else logs.latest_seq
    return {"ok": True, "latest_seq": latest_seq}


@app.get("/api/admin/account")
def admin_account():
    worker: DoubaoWorker | None = _state.get("worker")
    cfg = app_config.load()
    w_snap = worker.status_snapshot() if worker else {
        "state": "stopped",
        "ready": False,
        "tabs_open": 0,
        "tabs_target": cfg["pages"],
        "tabs_busy": 0,
        "transport": cfg["transport"],
        "fetch_bypass_remaining_s": int(_cooldown_fetch_blocked_remaining()),
        "uptime_s": 0,
        "slots": [],
    }
    cookie_db_real = os.path.expandvars(r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies")
    return {
        "account": session_info(_state.get("session"), _state.get("session_path")),
        "worker": w_snap,
        "desktop_cookie_db": r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies",
        "desktop_installed": os.path.isfile(cookie_db_real),
        "session_file": _sanitize_display_path(_state.get("session_path")),
    }


class AccountRefreshReq(BaseModel):
    restart_worker: bool = True


def _reset_account_guards_on_switch(old_sess: dict | None, new_sess: dict | None) -> None:
    old_cookies = (old_sess or {}).get("cookies") or {}
    new_cookies = (new_sess or {}).get("cookies") or {}
    old_sid = str(old_cookies.get("sessionid") or old_cookies.get("sessionid_ss") or old_cookies.get("sid_tt") or "").strip()
    new_sid = str(new_cookies.get("sessionid") or new_cookies.get("sessionid_ss") or new_cookies.get("sid_tt") or "").strip()
    if new_sid and new_sid != old_sid:
        requests_tracker.clear_free_quota_exhausted()
        requests_tracker.clear_cooldown()
        _cooldown_reset_fetch_risk()
        worker: DoubaoWorker | None = _state.get("worker")
        if worker is not None:
            worker.clear_fetch_bypass()
        logs.info("session", "检测到登录账号变更，已自动清除旧账号的冷却与免费额度耗尽标记")


@app.post("/api/admin/account/refresh")
async def admin_account_refresh(req: AccountRefreshReq | None = None):
    do_restart = True if req is None else req.restart_worker
    with _worker_state_lock:
        if _shutting_down:
            raise HTTPException(status_code=503, detail="服务正在关闭")
        cur_op = _state.get("worker_op")
        if cur_op is not None:
            raise HTTPException(
                status_code=409,
                detail="当前正在执行操作（%s），请等待完成后再提取登录态" % cur_op,
            )
        _state["worker_op"] = "refreshing"

    handed_off_to_restart = False
    try:
        try:
            sess = await asyncio.to_thread(extract_session)
        except Exception as exc:
            logs.error("session", "从豆包客户端提取登录态失败: %s" % exc)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if not sess.get("host_cookies"):
            raise HTTPException(status_code=400,
                                detail="未提取到 doubao.com 的登录 Cookie，请先登录豆包桌面客户端")
        old_sess = _state.get("session")
        save_session_file(sess, _state.get("session_path"))
        _state["session"] = sess
        _state["boot_error"] = None
        _state["session_expired"] = False
        _check_session_expiry_warning(sess, _state.get("session_path"))
        _reset_account_guards_on_switch(old_sess, sess)
        logs.info("session", "成功从豆包桌面客户端提取 %d 条 Cookie" % len(sess["host_cookies"]))
        restarting = False
        if do_restart:
            ok, _reason = restart_worker_async(sess, allow_from_refresh=True)
            restarting = ok
            handed_off_to_restart = ok
        return {
            "ok": True,
            "restarting": restarting,
            "account": session_info(sess, _state.get("session_path")),
        }
    finally:
        if not handed_off_to_restart:
            with _worker_state_lock:
                if _state.get("worker_op") == "refreshing":
                    _state["worker_op"] = None


class AccountImportReq(BaseModel):
    raw: str
    restart_worker: bool = True


@app.post("/api/admin/account/import")
def admin_account_import(req: AccountImportReq):
    try:
        sess = parse_import(req.raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if req.restart_worker:
        with _worker_state_lock:
            if _shutting_down:
                raise HTTPException(status_code=503, detail="服务正在关闭")
            cur_op = _state.get("worker_op")
            if cur_op is not None:
                raise HTTPException(
                    status_code=409,
                    detail="当前正在执行操作（%s），请稍后再导入并重启" % cur_op,
                )
    old_sess = _state.get("session")
    save_session_file(sess, _state.get("session_path"))
    _state["session"] = sess
    _state["boot_error"] = None
    _state["session_expired"] = False
    _check_session_expiry_warning(sess, _state.get("session_path"))
    _reset_account_guards_on_switch(old_sess, sess)
    logs.info("session", "已手动导入并保存 %d 条 Cookie" % len(sess["host_cookies"]))
    restarting = False
    if req.restart_worker:
        ok, _reason = restart_worker_async(sess)
        restarting = ok
    return {
        "ok": True,
        "restarting": restarting,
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

    def _apply(cfg: dict[str, Any]) -> dict[str, Any]:
        default_img = cfg.get("default_image_model") or "seedream-5.5"
        if not req.enabled and req.model_id == default_img:
            raise ValueError(
                "不能停用当前默认生图模型 %s，请先将其他生图模型设为默认" % req.model_id
            )
        disabled = set(cfg.get("disabled_models") or [])
        if req.enabled:
            disabled.discard(req.model_id)
        else:
            disabled.add(req.model_id)
        cfg["disabled_models"] = sorted(disabled)
        return cfg

    try:
        _mutate_config(_apply)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logs.info("server", "模型 %s 已设为%s" % (req.model_id, "启用" if req.enabled else "停用"))
    return admin_models()


class ModelDefaultReq(BaseModel):
    model_id: str


@app.post("/api/admin/models/default")
def admin_models_default(req: ModelDefaultReq):
    valid = {e["id"] for e in MODEL_CATALOG if e["kind"] in ("image", "work")}
    if req.model_id not in valid:
        raise HTTPException(status_code=400, detail="只能将生图模型设为默认")

    def _apply(cfg: dict[str, Any]) -> dict[str, Any]:
        disabled = set(cfg.get("disabled_models") or [])
        if req.model_id in disabled:
            raise ValueError("模型 %s 当前已停用，请先启用后再设为默认" % req.model_id)
        cfg["default_image_model"] = req.model_id
        return cfg

    try:
        _mutate_config(_apply)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logs.info("server", "默认生图模型已设为 %s" % req.model_id)
    return admin_models()


@app.get("/api/admin/requests")
def admin_requests(limit: int = 150, summary: bool = False):
    _reap_stale_active()
    eff_limit = max(1, min(150, int(limit)))
    worker: DoubaoWorker | None = _state.get("worker")
    w_snap = worker.status_snapshot() if worker else {
        "state": "stopped", "ready": False, "tabs_open": 0,
        "tabs_target": app_config.get("pages"), "tabs_busy": 0,
        "queue_depth": 0, "slots": [],
    }
    snap = requests_tracker.snapshot(limit_recent=1)
    return {
        "cooldown": snap["cooldown"],
        "free_quota": snap["free_quota"],
        "active": snap["active"],
        "recent": _list_recent_requests(limit=eff_limit, summary_only=summary),
        "worker": w_snap,
    }


@app.get("/api/admin/requests/{req_id}")
def admin_request_detail(req_id: str):
    _reap_stale_active()
    rec = _get_request_detail(req_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到请求记录 #%s" % req_id)
    return rec


@app.post("/api/admin/cooldown/clear")
def admin_cooldown_clear():
    requests_tracker.clear_cooldown()
    _cooldown_reset_fetch_risk()
    worker: DoubaoWorker | None = _state.get("worker")
    if worker is not None:
        worker.clear_fetch_bypass()
    logs.info("server", "已手动解除风控冷却与直连绕行保护状态")
    return {"ok": True, "cooldown": requests_tracker.cooldown_status()}


@app.post("/api/admin/quota/clear")
def admin_quota_clear():
    st = requests_tracker.clear_free_quota_exhausted()
    logs.info("server", "已手动清除今日免费生图额度耗尽标记")
    return {"ok": True, "free_quota": st}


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
        "config": _public_config(app_config.load(), mask_api_key=False),
        "defaults": app_config.DEFAULTS,
        "listen": _listen_info(),
        "pending_worker_restart": bool(_state.get("pending_worker_restart")),
        "pending_app_restart": bool(_state.get("pending_app_restart")),
    }


@app.put("/api/admin/config")
def admin_put_config(changes: dict[str, Any]):
    patch = dict(changes or {})
    current_pwd_input = str(patch.pop("current_admin_password", "") or "").strip()
    clear_pwd = bool(patch.pop("clear_admin_password", False))

    with _admin_pwd_lock:
        existing_cfg = app_config.load()
        existing_pwd = (existing_cfg.get("admin_password") or "").strip()
        modifying_pwd = False

        if clear_pwd:
            patch["admin_password"] = ""
            modifying_pwd = bool(existing_pwd)
        elif "admin_password" in patch:
            new_pwd = str(patch["admin_password"] or "").strip()
            if not new_pwd:
                # Blank input means "keep existing password unchanged" unless clear_admin_password=true.
                patch.pop("admin_password", None)
            else:
                patch["admin_password"] = new_pwd
                if existing_pwd and not hmac.compare_digest(new_pwd, existing_pwd):
                    modifying_pwd = True

        if modifying_pwd and existing_pwd:
            if not current_pwd_input or not hmac.compare_digest(current_pwd_input, existing_pwd):
                raise HTTPException(
                    status_code=403,
                    detail="修改或清除已设置的管理密码时，必须提供正确的当前管理密码",
                )

        try:
            new_cfg, changed = app_config.update(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    worker: DoubaoWorker | None = _state.get("worker")
    if worker is not None:
        _sync_worker_runtime_options(worker, new_cfg)

    needs_worker_restart = bool(set(changed) & app_config.RESTART_WORKER_KEYS)
    needs_app_restart = bool(set(changed) & app_config.RESTART_APP_KEYS)
    if worker is not None and (worker._thread and worker._thread.is_alive()):
        _state["pending_worker_restart"] = (
            int(new_cfg["pages"]) != int(worker._page_count)
            or bool(new_cfg["headless"]) != bool(worker._headless)
        )
    elif needs_worker_restart:
        _state["pending_worker_restart"] = True
    _state["pending_app_restart"] = (
        str(new_cfg["host"]) != str(_state["listen_host"])
        or int(new_cfg["port"]) != int(_state["listen_port"])
    )

    if changed:
        logs.info("server", "已保存服务配置，变更项: %s" % ", ".join(changed))
    return {
        "ok": True,
        "config": _public_config(new_cfg, mask_api_key=False),
        "changed": changed,
        "needs_worker_restart": needs_worker_restart,
        "needs_app_restart": needs_app_restart,
        "pending_worker_restart": bool(_state.get("pending_worker_restart")),
        "pending_app_restart": bool(_state.get("pending_app_restart")),
    }


@app.post("/api/admin/worker/start")
def admin_worker_start():
    ok, status = start_worker_async()
    if not ok:
        raise HTTPException(status_code=409, detail=status)
    return {"ok": True, "action": status}


@app.post("/api/admin/worker/stop")
def admin_worker_stop():
    ok, status = stop_worker_async()
    if not ok:
        raise HTTPException(status_code=409, detail=status)
    return {"ok": True, "action": status}


@app.post("/api/admin/worker/restart")
def admin_worker_restart():
    ok, status = restart_worker_async()
    if not ok:
        raise HTTPException(status_code=409, detail=status)
    return {"ok": True, "action": status}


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
UPDATE_FORCE_COOLDOWN_SECONDS = 30.0
_update_cache_lock = threading.Lock()
_update_singleflight_lock = threading.Lock()
_update_cache: dict[str, Any] = {
    "checked_at": 0.0,
    "last_attempt_at": 0.0,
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


def _cached_update_copy(cached: dict[str, Any]) -> dict[str, Any]:
    res = dict(cached)
    res["current_version"] = app_config.VERSION
    if res.get("latest_version"):
        res["has_update"] = compare_versions(app_config.VERSION, res["latest_version"]) < 0
    return res


def check_github_update(force: bool = False) -> dict[str, Any]:
    """Check latest GitHub Release with singleflight lock, 30m cache & 30s force cooldown."""
    def _try_cache(now_ts: float) -> dict[str, Any] | None:
        with _update_cache_lock:
            cached = _update_cache.get("data")
            checked_at = float(_update_cache.get("checked_at") or 0.0)
            last_attempt_at = float(_update_cache.get("last_attempt_at") or 0.0)
            if not force:
                if cached is not None and (now_ts - checked_at) < UPDATE_CACHE_TTL_SECONDS:
                    return _cached_update_copy(cached)
            else:
                if last_attempt_at > 0.0 and (now_ts - last_attempt_at) < UPDATE_FORCE_COOLDOWN_SECONDS:
                    if cached is not None:
                        return _cached_update_copy(cached)
                    rem = max(1, int(math.ceil(UPDATE_FORCE_COOLDOWN_SECONDS - (now_ts - last_attempt_at))))
                    return {
                        "ok": False,
                        "current_version": app_config.VERSION,
                        "latest_version": "",
                        "has_update": False,
                        "release_name": "",
                        "release_notes": "",
                        "release_url": _github_releases_url(),
                        "published_at": "",
                        "assets": [],
                        "checked_at": int(now_ts),
                        "error": f"检查更新过于频繁，请 {rem} 秒后再试",
                    }
        return None

    hit = _try_cache(time.time())
    if hit is not None:
        return hit

    with _update_singleflight_lock:
        now = time.time()
        hit = _try_cache(now)
        if hit is not None:
            return hit

        with _update_cache_lock:
            _update_cache["last_attempt_at"] = now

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
                _update_cache["last_attempt_at"] = now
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
async def admin_update_check(force: str = "false"):
    is_force = str(force or "").strip().lower() in ("1", "true", "yes", "on")
    return await asyncio.to_thread(check_github_update, is_force)


@app.get("/api/admin/version")
def admin_version():
    camoufox_exe = os.path.join(HERE, "camoufox", "camoufox.exe")
    camoufox_present = os.path.isfile(camoufox_exe)
    if not camoufox_present:
        try:
            import camoufox.pkgman as _pm
            launch_name = _pm.LAUNCH_FILE.get(_pm.OS_NAME, "camoufox.exe")
            install_dir = str(_pm.INSTALL_DIR)
            candidate = os.path.join(install_dir, launch_name)
            if os.path.isfile(candidate):
                camoufox_exe = candidate
                camoufox_present = True
            elif os.path.isdir(install_dir):
                for entry in os.listdir(install_dir):
                    sub = os.path.join(install_dir, entry, launch_name)
                    if os.path.isfile(sub):
                        camoufox_exe = sub
                        camoufox_present = True
                        break
        except Exception:
            pass
    return {
        "version": app_config.VERSION,
        "repo_url": _github_repo_url(),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "workspace": os.path.basename(os.path.abspath(HERE)) or ".",
        "config_path": _sanitize_display_path(app_config.CONFIG_PATH),
        "session_path": _sanitize_display_path(_state.get("session_path")),
        "log_dir": _sanitize_display_path(app_config.LOG_DIR),
        "data_dir": _sanitize_display_path(app_config.DATA_DIR),
        "camoufox_present": camoufox_present,
        "camoufox_path": _sanitize_display_path(camoufox_exe) if camoufox_present else "./camoufox/camoufox.exe",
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
    global _shutting_down
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    app_config.ensure_dirs()
    logs.reopen()
    with _worker_state_lock:
        _shutting_down = False
        _state["shutting_down"] = False
        _state["worker_op"] = None
        _state["pending_worker_restart"] = False
        _state["pending_app_restart"] = False
        _state["session_expired"] = False

    cfg = app_config.load()
    if listen:
        h, _, p = listen.rpartition(":")
        host = (h or "127.0.0.1").strip().strip("[]")
        port_num = int(p)
    else:
        host = str(cfg["host"] or "127.0.0.1").strip().strip("[]")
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
    global _shutting_down, _img_http_client
    with _worker_state_lock:
        _shutting_down = True
        _state["shutting_down"] = True
    logs.close()
    with _worker_op_lock:
        worker: DoubaoWorker | None = _state.get("worker")
        if worker is not None:
            logs.info("server", "正在关闭浏览器工作进程…")
            try:
                worker.stop()
            except Exception:
                pass
            _state["worker"] = None
    for store in (requests_tracker, usage_store):
        flush_fn = getattr(store, "flush", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass
    _shutdown_executors()
    with _img_http_lock:
        if _img_http_client is not None:
            try:
                _img_http_client.close()
            except Exception:
                pass
            _img_http_client = None
    logs.close()


def check_port_available(host: str, port_num: int) -> bool:
    clean_host = str(host or "127.0.0.1").strip().strip("[]")
    family = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((clean_host, port_num))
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
        host = (host or "127.0.0.1").strip().strip("[]")
        port_num = int(port_str)
    else:
        host = str(cfg["host"] or "127.0.0.1").strip().strip("[]")
        port_num = int(cfg["port"])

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
