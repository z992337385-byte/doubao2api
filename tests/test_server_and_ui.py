"""Offline integration tests for doubao_server, doubao_gui seams, static/app.js XSS, and build_release."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

import tests._isolation as _iso  # noqa: F401
import app_config
import doubao_gui
import doubao_server
import telemetry
from doubao_worker import DoubaoError
from scripts import build_release

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubWorker:
    def __init__(self, *, complete_fn=None, queue_depth_val: int = 0) -> None:
        self.state = "ready"
        self.is_ready = True
        self.started_at = 1.0
        self.last_error = None
        self._thread = None
        self._page_count = 2
        self._headless = True
        self._complete_fn = complete_fn
        self._queue_depth_val = queue_depth_val

    def queue_depth(self) -> int:
        return self._queue_depth_val

    def complete(self, *args, **kwargs):
        if self._complete_fn is not None:
            return self._complete_fn(*args, **kwargs)
        return {"text": "ok", "images": [], "events": [], "raw_length": 2, "transport": "fetch"}

    def status_snapshot(self) -> dict:
        return {
            "state": self.state,
            "ready": self.is_ready,
            "tabs_open": 1,
            "tabs_target": 2,
            "tabs_busy": 0,
            "transport": "auto",
            "fetch_bypass_remaining_s": 0,
            "queue_depth": self._queue_depth_val,
            "has_identity": True,
            "uptime_s": 10,
            "last_error": None,
            "crash_count": 0,
            "restart_count": 0,
            "slots": [],
        }

    def update_runtime_options(self, **kwargs) -> None:
        pass

    def clear_fetch_bypass(self) -> None:
        pass

    def stop(self) -> None:
        self.state = "stopped"
        self.is_ready = False


class TestServerIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db2api_srv_")
        self.base = self._tmp.name
        _iso.redirect_app_config(self.base)
        app_config.reset()

        self.logs = telemetry.LogHub(log_dir=app_config.LOG_DIR)
        self.cooldown = telemetry.CooldownState(data_dir=app_config.DATA_DIR)
        self.rt = telemetry.RequestTracker(data_dir=app_config.DATA_DIR, cooldown_state=self.cooldown)
        self.usage = telemetry.UsageStore(data_dir=app_config.DATA_DIR)

        self._patches = [
            mock.patch.object(telemetry, "logs", self.logs),
            mock.patch.object(telemetry, "cooldown", self.cooldown),
            mock.patch.object(telemetry, "requests_tracker", self.rt),
            mock.patch.object(telemetry, "usage_store", self.usage),
            mock.patch.object(doubao_server, "logs", self.logs),
            mock.patch.object(doubao_server, "requests_tracker", self.rt),
            mock.patch.object(doubao_server, "usage_store", self.usage),
        ]
        for p in self._patches:
            p.start()

        self._saved_state = dict(doubao_server._state)
        doubao_server._state.update({
            "worker": _StubWorker(),
            "session": None,
            "session_path": app_config.SESSION_PATH,
            "listen_host": "127.0.0.1",
            "listen_port": 2077,
            "boot_error": None,
            "session_expired": False,
            "worker_op": None,
            "pending_worker_restart": False,
            "pending_app_restart": False,
            "shutting_down": False,
        })
        doubao_server._shutting_down = False

        self.local_client = TestClient(
            doubao_server.app,
            base_url="http://127.0.0.1:2077",
            client=("127.0.0.1", 50000),
            raise_server_exceptions=False,
        )
        self.remote_client = TestClient(
            doubao_server.app,
            base_url="http://127.0.0.1:2077",
            client=("10.20.30.40", 50000),
            raise_server_exceptions=False,
        )

    def tearDown(self) -> None:
        self.local_client.close()
        self.remote_client.close()
        doubao_server._state.clear()
        doubao_server._state.update(self._saved_state)
        self.rt.flush()
        self.usage.flush()
        self.logs.close()
        for p in reversed(self._patches):
            p.stop()
        _iso.redirect_app_config(_iso._BOOT_TMP_DIR)
        self._tmp.cleanup()

    def test_cors_default_blocks_cross_origin_and_allows_whitelist(self) -> None:
        # Default (empty api_key & empty cors_allow_origins): reject cross-origin and never send '*'
        r_cross = self.local_client.get("/healthz", headers={"Origin": "https://evil.example"})
        self.assertEqual(r_cross.status_code, 403)
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in r_cross.headers})

        r_opt = self.local_client.options("/v1/models", headers={"Origin": "https://evil.example"})
        self.assertEqual(r_opt.status_code, 403)

        # Configure explicit whitelist
        app_config.update({"cors_allow_origins": ["https://good.example"]})
        r_ok = self.local_client.get("/healthz", headers={"Origin": "https://good.example"})
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.headers.get("access-control-allow-origin"), "https://good.example")

        r_bad = self.local_client.get("/healthz", headers={"Origin": "https://evil.example"})
        self.assertEqual(r_bad.status_code, 403)

    def test_admin_auth_no_api_key_escalation_no_testclient_loopback_and_dns_rebinding(self) -> None:
        app_config.update({"api_key": "sk-inference-only", "admin_password": ""})

        # auth/status must always report can_use_api_key=False
        st = self.remote_client.get("/api/admin/auth/status").json()
        self.assertFalse(st["local"])
        self.assertTrue(st["auth_required"])
        self.assertFalse(st["can_use_api_key"])

        # Remote caller presenting inference api_key MUST NOT gain admin access
        r_esc = self.remote_client.get(
            "/api/admin/overview",
            headers={"Authorization": "Bearer sk-inference-only", "X-Admin-Token": "sk-inference-only"},
        )
        self.assertEqual(r_esc.status_code, 403)

        # Default TestClient host "testclient" must NOT be treated as loopback
        with TestClient(doubao_server.app, base_url="http://127.0.0.1:2077") as tc_default:
            r_tc = tc_default.get("/api/admin/overview")
            self.assertEqual(r_tc.status_code, 403)

        # DNS Rebinding guard: non-loopback Host header blocked even from 127.0.0.1
        r_rebind = self.local_client.get("/api/admin/overview", headers={"Host": "rebind.evil.com:2077"})
        self.assertEqual(r_rebind.status_code, 403)

    def test_healthz_minimal_and_openai_errors_400_404_413_500(self) -> None:
        r_hz = self.local_client.get("/healthz")
        self.assertEqual(r_hz.status_code, 200)
        self.assertEqual(set(r_hz.json().keys()), {"status", "ready", "version", "queue_depth"})

        # 400 validation error (n=5 out of 1..4) -> OpenAI error envelope
        r_400 = self.local_client.post("/v1/images/generations", json={"prompt": "cat", "n": 5})
        self.assertEqual(r_400.status_code, 400)
        self.assertEqual(r_400.json()["error"]["type"], "invalid_request_error")

        # 404 unknown chat model
        r_404 = self.local_client.post(
            "/v1/chat/completions",
            json={"model": "nonexistent-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r_404.status_code, 404)
        self.assertEqual(r_404.json()["error"]["code"], "model_not_found")

        # 413 body size limit via Content-Length and chunked stream
        r_413_cl = self.local_client.post(
            "/v1/chat/completions",
            content=b"x" * (doubao_server.MAX_V1_BODY_BYTES + 64),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r_413_cl.status_code, 413)
        self.assertEqual(r_413_cl.json()["error"]["code"], "request_too_large")

        # Chunked body without Content-Length exceeding MAX_IMPORT_BODY_BYTES
        async def _send_chunked_oversize() -> int:
            sent_status = 0
            chunks = [b"a" * 200_000, b"b" * 200_000, b"c" * 200_000]
            idx = 0

            async def receive():
                nonlocal idx
                if idx < len(chunks):
                    body = chunks[idx]
                    idx += 1
                    return {"type": "http.request", "body": body, "more_body": idx < len(chunks)}
                return {"type": "http.disconnect"}

            async def send(msg):
                nonlocal sent_status
                if msg["type"] == "http.response.start":
                    sent_status = msg["status"]

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "path": "/api/admin/account/import",
                "raw_path": b"/api/admin/account/import",
                "query_string": b"",
                "headers": [(b"host", b"127.0.0.1:2077")],
                "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 2077),
                "scheme": "http",
            }
            await doubao_server.app(scope, receive, send)
            return sent_status

        self.assertEqual(asyncio.run(_send_chunked_oversize()), 413)

        # 500 unhandled exception must not leak internal secret message
        def _boom(*args, **kwargs):
            raise RuntimeError("INTERNAL_SECRET_TRACE_999")

        doubao_server._state["worker"] = _StubWorker(complete_fn=_boom)
        r_500 = self.local_client.post(
            "/v1/chat/completions",
            json={"model": "doubao", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r_500.status_code, 500)
        body_500 = r_500.json()
        self.assertEqual(body_500["error"]["type"], "server_error")
        self.assertNotIn("INTERNAL_SECRET_TRACE_999", body_500["error"]["message"])

    def test_msg_text_null_and_multimodal_400(self) -> None:
        self.assertEqual(
            doubao_server._msg_text([{"type": "text", "text": None}, {"type": "text", "text": "hello"}]),
            "hello",
        )
        r = self.local_client.post(
            "/v1/chat/completions",
            json={
                "model": "doubao",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe"},
                            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], "unsupported_content_type")

    def test_download_image_ssrf_and_magic_bytes(self) -> None:
        # Non-HTTPS rejected
        with self.assertRaises(doubao_server._ImageValidationError):
            doubao_server._validate_image_url("http://p1.byteimg.com/img.png")
        # Non-whitelisted domain rejected
        with self.assertRaises(doubao_server._ImageValidationError):
            doubao_server._validate_image_url("https://evil.example.com/img.png")
        # Private/loopback IP rejected
        with mock.patch("doubao_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(doubao_server._ImageValidationError):
                doubao_server._validate_image_url("https://p1.byteimg.com/img.png")
        with mock.patch("doubao_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            with self.assertRaises(doubao_server._ImageValidationError):
                doubao_server._validate_image_url("https://p1.byteimg.com/img.png")

        # Magic-byte validation: HTML rejected, PNG & AVIF accepted
        with self.assertRaises(ValueError):
            doubao_server._detect_image_mime(b"<html>not an image</html>")
        self.assertEqual(doubao_server._detect_image_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16), "image/png")
        self.assertEqual(doubao_server._detect_image_mime(b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00"), "image/avif")

        # Full download_image with public IP and mocked httpx transport
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=png_bytes))
        fake_client = httpx.Client(transport=transport, follow_redirects=False)
        try:
            with (
                mock.patch("doubao_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
                mock.patch("doubao_server._get_image_http_client", return_value=fake_client),
            ):
                got = doubao_server.download_image("https://p1.byteimg.com/tos/ok.png", retries=1)
                self.assertEqual(got, png_bytes)
        finally:
            fake_client.close()

    def test_admin_overview_config_requests_logs_clear_and_model_toggle(self) -> None:
        app_config.update({"api_key": "sk-super-secret-key-1234", "admin_password": "old-admin-password"})

        # Overview masks api_key and exposes pending_*_restart + meta
        r_ov = self.local_client.get("/api/admin/overview")
        self.assertEqual(r_ov.status_code, 200)
        ov = r_ov.json()
        self.assertNotIn("api_key", ov["config"])
        self.assertTrue(ov["config"]["has_api_key"])
        self.assertIn("****", ov["config"]["api_key_masked"])
        self.assertIn("pending_worker_restart", ov)
        self.assertIn("pending_app_restart", ov)
        self.assertEqual(ov["meta"]["max_image_n"], 4)

        # GET /api/admin/config returns full api_key
        r_cfg = self.local_client.get("/api/admin/config")
        self.assertEqual(r_cfg.status_code, 200)
        self.assertEqual(r_cfg.json()["config"]["api_key"], "sk-super-secret-key-1234")

        # PUT /api/admin/config changing admin_password requires current_admin_password
        r_pwd_fail = self.local_client.put("/api/admin/config", json={"admin_password": "new-password"})
        self.assertEqual(r_pwd_fail.status_code, 403)
        r_pwd_ok = self.local_client.put(
            "/api/admin/config",
            json={"admin_password": "new-password", "current_admin_password": "old-admin-password"},
        )
        self.assertEqual(r_pwd_ok.status_code, 200)

        # Requests summary vs detail
        self.rt.start(req_id="rdet1", kind="chat", model="doubao", backend="Doubao", prompt="full secret prompt text")
        self.rt.finish("rdet1", status="error", http_status=502, error="full error message")
        r_sum = self.local_client.get("/api/admin/requests?limit=150&summary=1")
        self.assertEqual(r_sum.status_code, 200)
        recent = r_sum.json()["recent"]
        self.assertEqual(len(recent), 1)
        self.assertNotIn("prompt_full", recent[0])
        self.assertNotIn("error_full", recent[0])

        r_det = self.local_client.get("/api/admin/requests/rdet1")
        self.assertEqual(r_det.status_code, 200)
        self.assertEqual(r_det.json()["prompt_full"], "full secret prompt text")
        self.assertEqual(r_det.json()["error_full"], "full error message")

        # POST /api/admin/logs/clear returns latest_seq
        self.logs.info("test", "before clear")
        r_clr = self.local_client.post("/api/admin/logs/clear")
        self.assertEqual(r_clr.status_code, 200)
        clr_body = r_clr.json()
        self.assertTrue(clr_body["ok"])
        self.assertIsInstance(clr_body["latest_seq"], int)
        self.assertGreaterEqual(clr_body["latest_seq"], 1)

        # POST /api/admin/models/toggle forbids disabling default_image_model
        r_tog = self.local_client.post(
            "/api/admin/models/toggle",
            json={"model_id": "seedream-5.5", "enabled": False},
        )
        self.assertEqual(r_tog.status_code, 400)

    def test_cross_module_seams_cooldown_429_ipv6_and_gui_restart_tuple(self) -> None:
        # 1. Worker cooldown interception (risk_control=False, http_status=429) -> HTTP 429 (not 502)
        def _cd_intercept(*args, **kwargs):
            raise DoubaoError("冷却期拦截", code="cooldown_active", risk_control=False, http_status=429)

        doubao_server._state["worker"] = _StubWorker(complete_fn=_cd_intercept)
        r_chat_429 = self.local_client.post(
            "/v1/chat/completions",
            json={"model": "doubao", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r_chat_429.status_code, 429)
        self.assertEqual(r_chat_429.json()["error"]["type"], "rate_limit_error")
        # Must NOT have escalated cooldown_hits
        self.assertEqual(self.cooldown.cooldown_status()["total_hits"], 0)

        # 2. IPv6 listen normalization
        doubao_server._state["listen_host"] = "[::1]"
        doubao_server._state["listen_port"] = 2077
        info = doubao_server._listen_info()
        self.assertEqual(info["host"], "::1")
        self.assertEqual(info["base_url"], "http://[::1]:2077")

        # 3. doubao_gui._restart_worker unpacks (False, reason) tuple as warning
        tray = object.__new__(doubao_gui.NativeTrayApp)
        notified: list[tuple[str, str, int]] = []
        done_ev = threading.Event()

        def _fake_notify(title: str, text: str, flags: int = 0) -> None:
            notified.append((title, text, flags))
            done_ev.set()

        tray._notify = _fake_notify
        with mock.patch.object(doubao_server, "restart_worker_async", return_value=(False, "正在重启中")):
            tray._restart_worker()
            self.assertTrue(done_ev.wait(timeout=3.0))
        self.assertEqual(len(notified), 1)
        self.assertIn("正在重启中", notified[0][1])
        self.assertEqual(notified[0][2], doubao_gui.NIIF_WARNING)


class TestStaticUIAndReleasePackager(unittest.TestCase):
    def test_node_syntax_and_markdown_xss_zero_injection(self) -> None:
        app_js = REPO_ROOT / "static" / "app.js"
        chk = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True, timeout=15)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        # Extract and run real Markdown sanitizer functions in Node VM against XSS payloads
        node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) throw new Error('Missing function ' + name);
  let depth = 0, started = false, end = idx;
  for (let i = idx; i < src.length; i++) {
    const ch = src[i];
    if (ch === '{') { depth++; started = true; }
    else if (ch === '}') {
      depth--;
      if (started && depth === 0) { end = i + 1; break; }
    }
  }
  return src.slice(idx, end);
}

const needed = [
  'esc', 'normalizeSafeHttpUrl', 'isSafeHttpUrl',
  'formatEmphasis', 'renderInlineMd', 'renderMarkdownSafe'
].map(extractFn).join('\n\n');

const ctx = { URL, window: { location: { origin: 'http://127.0.0.1:2077' } } };
vm.createContext(ctx);
vm.runInContext(needed, ctx);

const payloads = [
  '![a](https://a.com/[x) ](https://a/onerror=alert(1)//)',
  '![x](javascript:alert(1))',
  '[click](javascript:alert(1))',
  '[data](data:text/html,<script>alert(1)</script>)',
  '<img src=x onerror=alert(1)>',
  '<script>alert(1)</script>',
  '[a](https://example.com/" onmouseover="alert(1))',
  '![a](https://example.com/`onerror=alert(1))',
  'normal **bold** and `inline <script>` and [safe](https://example.com/a?x=1&y=2)'
];

for (const p of payloads) {
  const html = ctx.renderMarkdownSafe(p);
  if (/<script\b/i.test(html)) throw new Error('Script tag leaked for: ' + p + ' => ' + html);
  // Check actual emitted HTML tags only (escaped plain text like &lt;img onerror=...&gt; is inert).
  const tags = html.match(/<[^>]+>/g) || [];
  for (const tag of tags) {
    if (/\son[a-z]+\s*=/i.test(tag)) throw new Error('Event handler in tag for: ' + p + ' => ' + tag);
    if (/\s(?:href|src)\s*=\s*["']?\s*(?:javascript|data|vbscript):/i.test(tag)) {
      throw new Error('Unsafe URL in tag for: ' + p + ' => ' + tag);
    }
  }
}
console.log('XSS_CHECK_OK');
"""
        res = subprocess.run(
            ["node", "-e", node_probe, str(app_js)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn("XSS_CHECK_OK", res.stdout)

    def test_build_release_dry_run_and_security_assertions(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "build_release.py"), "--dry-run"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn("[DRY-RUN OK]", res.stdout)

        for bad in (
            "pkg/session.json",
            "pkg/config.json",
            "pkg/data/browser_profile/cookies.sqlite",
            "pkg/logs/doubao2api.log",
            "pkg/app_config.py.bak-123",
            "pkg/.env.local",
            "pkg/config.json.corrupt.123",
            "pkg/Doubao2API.exe",
        ):
            with self.assertRaises(build_release.ReleaseSecurityError, msg=f"Should reject {bad}"):
                build_release.assert_safe_manifest([bad])


if __name__ == "__main__":
    unittest.main()
