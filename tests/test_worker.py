"""Offline unit tests for doubao_worker (SSE parsing, images, cookies, risk/auth, UI poll, cancel)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests._isolation as _iso  # noqa: F401
import doubao_worker
from doubao_worker import (
    BLOCK_TEXT,
    DoubaoError,
    DoubaoWorker,
    WorkerPage,
    extract_images,
    extract_text,
)


def _make_worker(profile_dir: str, session: dict | None = None, **kwargs) -> DoubaoWorker:
    sess = session if session is not None else {
        "cookies": {"sessionid": "test_sid_1234567890"},
        "host_cookies": [],
        "extracted_at": int(time.time()),
    }
    return DoubaoWorker(sess, user_data_dir=profile_dir, log=lambda _m: None, **kwargs)


class _FakeContext:
    def __init__(self, initial_cookies: list[dict] | None = None) -> None:
        self._cookies: list[dict] = list(initial_cookies or [])
        self.added_batches: list[list[dict]] = []
        self.cleared_filters: list[dict] = []

    def cookies(self, urls=None) -> list[dict]:
        return list(self._cookies)

    def add_cookies(self, items: list[dict]) -> None:
        self.added_batches.append(list(items))
        self._cookies.extend(items)

    def clear_cookies(self, **kwargs) -> None:
        self.cleared_filters.append(dict(kwargs))
        name = kwargs.get("name")
        if name:
            self._cookies = [c for c in self._cookies if c.get("name") != name]
        else:
            self._cookies.clear()


class TestWorkerSSEAndImages(unittest.TestCase):
    def test_sse_block_id_merge_preserves_repeated_substrings(self) -> None:
        events = [
            {
                "event": "STREAM_MSG_NOTIFY",
                "data": {
                    "content": {
                        "content_block": [
                            {"block_id": "b1", "block_type": BLOCK_TEXT, "content": {"text_block": {"text": "ha"}}},
                        ]
                    }
                },
            },
            {
                "event": "STREAM_CHUNK",
                "data": {
                    "patch_op": [
                        {
                            "op_type": "append",
                            "block_id": "b1",
                            "patch_value": {
                                "block_type": BLOCK_TEXT,
                                "content": {"text_block": {"text": "ha"}},
                            },
                        },
                        {
                            "op_type": "auto",
                            "block_id": "b1",
                            "patch_value": {
                                "block_type": BLOCK_TEXT,
                                "content": {"text_block": {"text": "ha"}},
                            },
                        },
                        {
                            "op_type": "append",
                            "block_id": "b2",
                            "patch_value": {
                                "block_type": BLOCK_TEXT,
                                "content": {"text_block": {"text": "second block"}},
                            },
                        },
                    ]
                },
            },
        ]
        # Repeated "ha" must NEVER be dropped by substring heuristics
        text = extract_text(events)
        self.assertEqual(text, "hahaha\nsecond block")

    def test_emit_events_delta_single_source_no_duplicate_with_chunk_delta(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_w_") as tmp:
            w = _make_worker(tmp)
            emitted: list[str] = []
            task: dict = {"on_delta": emitted.append}
            events = [
                {"event": "CHUNK_DELTA", "data": {"text": "你好"}},
                {
                    "event": "STREAM_CHUNK",
                    "data": {
                        "content": {
                            "content_block": [
                                {"block_id": "b1", "block_type": BLOCK_TEXT, "content": {"text_block": {"text": "你好世界"}}},
                            ]
                        }
                    },
                },
                {"event": "CHUNK_DELTA", "data": {"text": "世界"}},
            ]
            w._emit_events_delta(task, events)
            self.assertEqual("".join(emitted), "你好世界")

    def test_extract_images_dedup_prefers_ori_and_higher_res(self) -> None:
        events = [
            {
                "event": "STREAM_CHUNK",
                "data": {
                    "creation_block": {
                        "creations": [
                            {
                                "id": "item-1",
                                "image": {
                                    "key": "rc_gen_image/abc123",
                                    "image_thumb": {
                                        "url": "https://p1.byteimg.com/tos/rc_gen_image/abc123~tplv-thumb.jpeg?sig=1",
                                        "width": 256,
                                        "height": 256,
                                    },
                                    "image_preview": {
                                        "url": "https://p2.byteimg.com/tos/rc_gen_image/abc123~tplv-prev.webp?sig=2",
                                        "width": 768,
                                        "height": 768,
                                    },
                                },
                            }
                        ]
                    }
                },
            },
            {
                "event": "STREAM_CHUNK",
                "data": {
                    "creation_block": {
                        "creations": [
                            {
                                "id": "item-1",
                                "image": {
                                    "key": "rc_gen_image/abc123",
                                    "image_ori": {
                                        "url": "https://p3.byteimg.com/tos/rc_gen_image/abc123~tplv-ori.png?sig=3",
                                        "width": 1536,
                                        "height": 1024,
                                    },
                                    "image_ori_raw": {
                                        "url": "https://p3.byteimg.com/tos/rc_gen_image/abc123~tplv-raw.png?sig=4",
                                        "width": 2048,
                                        "height": 2048,
                                    },
                                },
                            }
                        ]
                    }
                },
            },
        ]
        imgs = extract_images(events)
        self.assertEqual(len(imgs), 1)
        self.assertIn("tplv-raw.png", imgs[0]["url"])
        self.assertEqual(imgs[0]["width"], 2048)
        self.assertEqual(imgs[0]["height"], 2048)


class TestWorkerCookiesAndGuards(unittest.TestCase):
    def test_seed_cookies_preserves_renewed_profile_and_host_only_semantics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_prof_") as tmp:
            future = int(time.time()) + 86400 * 10
            sess = {
                "cookies": {"sessionid": "sid_aaa"},
                "extracted_at": int(time.time()) - 100,
                "host_cookies": [
                    {
                        "host": "www.doubao.com",
                        "name": "sessionid",
                        "value": "sid_aaa",
                        "path": "/",
                        "secure": True,
                        "httpOnly": True,
                        "host_only": True,
                        "expires": future,
                    },
                    {
                        "host": ".doubao.com",
                        "name": "sid_guard",
                        "value": "guard_val",
                        "path": "/",
                        "secure": True,
                        "httpOnly": False,
                        "host_only": False,
                        "expires": future,
                    },
                    {
                        "host": ".doubao.com",
                        "name": "s_v_web_id",
                        "value": "fp_from_file",
                        "path": "/",
                        "secure": True,
                        "httpOnly": False,
                        "host_only": False,
                        "expires": future,
                    },
                ],
            }
            w = _make_worker(tmp, session=sess)
            w._persistent = True

            # 1. Empty profile: seeds cookies with host_only -> url (no domain) and domain -> domain
            ctx1 = _FakeContext(initial_cookies=[
                {"name": "s_v_web_id", "value": "fp_existing_profile", "domain": ".doubao.com", "expires": future},
            ])
            w._seed_cookies(ctx1)
            self.assertEqual(len(ctx1.added_batches), 1)
            by_name = {c["name"]: c for c in ctx1.added_batches[0]}
            self.assertIn("url", by_name["sessionid"])
            self.assertNotIn("domain", by_name["sessionid"])
            self.assertEqual(by_name["sessionid"]["expires"], float(future))
            self.assertEqual(by_name["sid_guard"]["domain"], ".doubao.com")
            # Existing valid device cookie is preserved (not overwritten)
            self.assertNotIn("s_v_web_id", by_name)

            # 2. Restart with same/older session.json while profile has valid auth cookie:
            #    must NOT overwrite auto-renewed profile cookies!
            ctx2 = _FakeContext(initial_cookies=[
                {"name": "sessionid", "value": "sid_auto_renewed", "url": "https://www.doubao.com", "expires": future + 5000},
                {"name": "s_v_web_id", "value": "fp_existing_profile", "domain": ".doubao.com", "expires": future},
            ])
            w._seed_cookies(ctx2)
            self.assertEqual(ctx2.added_batches, [], "Restart must not overwrite auto-renewed profile cookies")

    def test_cooldown_interception_queue_depth_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_q_") as tmp:
            w = _make_worker(tmp, cooldown_checker=lambda: (True, 45.0, "risk active"))
            ev1 = threading.Event()
            t1 = {"id": "t1", "_cancel": threading.Event()}
            ev2 = threading.Event()
            t2 = {"id": "t2", "_cancel": threading.Event()}
            with w._queue_lock:
                w._queue.append((t1, ev1))
                w._queue.append((t2, ev2))
            with w._inflight_lock:
                w._inflight.append({"id": "inflight1"})

            self.assertEqual(w.queue_depth(), 3)

            w._drain_queue_on_cooldown(45.0, "risk active")
            self.assertTrue(ev1.is_set())
            self.assertTrue(ev2.is_set())
            self.assertEqual(t1["error_http_status"], 429)
            self.assertEqual(t1["error_code"], "cooldown_active")
            self.assertFalse(t1["risk_control"])
            self.assertEqual(w.queue_depth(), 1)

            # Cancelled queued task is dropped cleanly by _has_live_queued_task
            cancel_ev = threading.Event()
            cancel_ev.set()
            done_c = threading.Event()
            tc = {"id": "tc", "_cancel": cancel_ev}
            with w._queue_lock:
                w._queue.append((tc, done_c))
            self.assertFalse(w._has_live_queued_task())
            self.assertTrue(done_c.is_set())
            self.assertEqual(tc["error_code"], "cancelled")

    def test_poll_fetch_turn_429_and_401_session_expired(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_fetch_") as tmp:
            expired_calls: list[bool] = []
            w = _make_worker(tmp, on_session_expired=lambda: expired_calls.append(True))

            page_429 = mock.MagicMock()
            page_429.evaluate.return_value = {"done": True, "status": 429, "error": "HTTP 429", "delta": "", "offset": 0}
            slot_429 = WorkerPage(0, page_429)
            task_429 = {"_req_id": "r1", "_offset": 0, "_sse_buf": "", "_sse_scan_pos": 0, "_started": time.time(), "timeout": 60}
            with self.assertRaises(DoubaoError) as ctx:
                w._poll_fetch_turn(slot_429, task_429)
            self.assertTrue(ctx.exception.risk_control)
            self.assertEqual(ctx.exception.http_status, 429)

            page_401 = mock.MagicMock()
            page_401.evaluate.return_value = {"done": True, "status": 401, "error": "HTTP 401", "delta": "", "offset": 0}
            slot_401 = WorkerPage(0, page_401)
            task_401 = {"_req_id": "r2", "_offset": 0, "_sse_buf": "", "_sse_scan_pos": 0, "_started": time.time(), "timeout": 60}
            with self.assertRaises(DoubaoError) as ctx2:
                w._poll_fetch_turn(slot_401, task_401)
            self.assertEqual(ctx2.exception.code, "session_expired")
            self.assertEqual(ctx2.exception.http_status, 401)
            self.assertEqual(len(expired_calls), 1)

    def test_poll_ui_turn_never_calls_resp_text_when_unfinished_and_handles_429_401(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_ui_") as tmp:
            expired_calls: list[bool] = []
            w = _make_worker(tmp, on_session_expired=lambda: expired_calls.append(True))

            # 1. resp_finished=False -> MUST NOT call resp.text()
            fake_page = mock.MagicMock()
            fake_page.evaluate.return_value = {
                "fresh": 0,
                "tail": "generating...",
                "msgLen": 13,
                "hasStopBtn": True,
                "busy": True,
            }
            slot = WorkerPage(0, fake_page)
            fake_resp = mock.MagicMock()
            fake_resp.status = 200
            fake_resp.request = object()
            fake_resp.text.side_effect = AssertionError("resp.text() must NEVER be called while resp_finished=False")
            slot.responses.append(fake_resp)

            task = {
                "_started": time.time(),
                "timeout": 120.0,
                "_grace_used": False,
                "_next_poll_at": 0.0,
                "_cancel": threading.Event(),
                "_baseline": [],
                "_quiet": 0,
            }
            finished = w._poll_ui_turn(slot, task)
            self.assertFalse(finished)
            fake_resp.text.assert_not_called()

            # 2. HTTP 429 in UI turn -> risk_control=True, http_status=429
            fake_resp.status = 429
            task["_next_poll_at"] = 0.0
            with self.assertRaises(DoubaoError) as ctx_429:
                w._poll_ui_turn(slot, task)
            self.assertTrue(ctx_429.exception.risk_control)
            self.assertEqual(ctx_429.exception.http_status, 429)

            # 3. HTTP 401 in UI turn -> code="session_expired", http_status=401
            fake_resp.status = 401
            task["_next_poll_at"] = 0.0
            with self.assertRaises(DoubaoError) as ctx_401:
                w._poll_ui_turn(slot, task)
            self.assertEqual(ctx_401.exception.code, "session_expired")
            self.assertEqual(ctx_401.exception.http_status, 401)
            self.assertEqual(len(expired_calls), 1)


if __name__ == "__main__":
    unittest.main()
