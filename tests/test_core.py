"""Offline unit tests for app_config, telemetry, and doubao_session."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import tests._isolation as _iso  # noqa: F401  # must precede telemetry/app imports
import app_config
import doubao_session
import telemetry


class TestAppConfig(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db2api_cfg_")
        self.base = self._tmp.name
        _iso.redirect_app_config(self.base)

    def tearDown(self) -> None:
        _iso.ensure_isolated_env()
        _iso.redirect_app_config(_iso._BOOT_TMP_DIR)
        self._tmp.cleanup()

    def test_atomic_mutate_concurrent_no_lost_updates(self) -> None:
        app_config.reset()
        errors: list[Exception] = []
        n_threads = 10

        def _worker(idx: int) -> None:
            try:
                def _fn(cfg: dict) -> None:
                    origins = list(cfg.get("cors_allow_origins") or [])
                    origins.append(f"https://app-{idx}.example.com")
                    cfg["cors_allow_origins"] = origins
                app_config.mutate(_fn)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        loaded = app_config.load()
        self.assertEqual(len(loaded["cors_allow_origins"]), n_threads)
        for i in range(n_threads):
            self.assertIn(f"https://app-{i}.example.com", loaded["cors_allow_origins"])

    def test_fail_closed_runtime_and_cold_start_corruption(self) -> None:
        # 1. Runtime corruption: retain previous valid in-memory cache (fail-closed)
        app_config.update({"admin_password": "secret-admin-password", "pages": 3})
        before = app_config.load()
        self.assertEqual(before["admin_password"], "secret-admin-password")
        self.assertEqual(before["pages"], 3)

        with open(app_config.CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write("{corrupt json !!!")
        # Bump mtime so stat changes reliably even on coarse filesystems
        st = os.stat(app_config.CONFIG_PATH)
        os.utime(app_config.CONFIG_PATH, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        after = app_config.load()
        self.assertEqual(after["admin_password"], "secret-admin-password")
        self.assertEqual(after["pages"], 3)

        # 2. Cold-start corruption: backup to .corrupt.<ts>, mark corrupt, keep original intact
        _iso.reset_app_config_cache()
        cold = app_config.load()
        self.assertTrue(app_config.is_corrupt_on_load())
        self.assertEqual(cold["port"], app_config.DEFAULTS["port"])
        with open(app_config.CONFIG_PATH, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{corrupt json !!!")
        backups = [fn for fn in os.listdir(self.base) if fn.startswith("config.json.corrupt.")]
        self.assertTrue(backups, "Expected a .corrupt.<ts> backup on cold-start corruption")

    def test_persist_calls_fsync(self) -> None:
        with mock.patch("app_config.os.fsync", wraps=os.fsync) as m_fsync:
            app_config.update({"pages": 4})
            self.assertGreaterEqual(m_fsync.call_count, 1)

    def test_validation_nan_empty_host_and_default_model_guard(self) -> None:
        with self.assertRaises(ValueError):
            app_config.update({"work_credit_per_image": float("nan")})
        with self.assertRaises(ValueError):
            app_config.update({"work_credit_per_image": float("inf")})
        with self.assertRaises(ValueError):
            app_config.update({"host": ""})
        with self.assertRaises(ValueError):
            app_config.update({"host": "127.0.0.1\nX-Injected: 1"})
        with self.assertRaises(ValueError):
            app_config.update({
                "default_image_model": "seedream-5.5",
                "disabled_models": ["seedream-5.5"],
            })
        with self.assertRaises(ValueError):
            app_config.update({"cors_allow_origins": ["javascript:alert(1)"]})

        cfg, changed = app_config.update({
            "cors_allow_origins": ["https://studio.example.com/"],
            "disabled_models": ["seedream-4.0"],
        })
        self.assertEqual(cfg["cors_allow_origins"], ["https://studio.example.com"])
        self.assertIn("cors_allow_origins", changed)


class TestTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db2api_tel_")
        self.base = self._tmp.name
        self.data_dir = os.path.join(self.base, "data")
        self.log_dir = os.path.join(self.base, "logs")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loghub_async_subscribe_drop_oldest_clear_and_rotation(self) -> None:
        hub = telemetry.LogHub(log_dir=self.log_dir)
        try:
            async def _run() -> None:
                loop = asyncio.get_running_loop()
                q: asyncio.Queue = asyncio.Queue(maxsize=2)
                sub = hub.subscribe(loop, q)
                hub.info("test", "m1")
                hub.info("test", "m2")
                hub.info("test", "m3")
                await asyncio.sleep(0.05)
                items = []
                while not q.empty():
                    items.append(q.get_nowait())
                # Drop-oldest keeps newest 2 entries (m2, m3)
                self.assertEqual([x["message"] for x in items], ["m2", "m3"])

                latest = hub.clear()
                self.assertEqual(latest, items[-1]["seq"])
                self.assertEqual(hub.query(since_seq=0)["entries"], [])

                hub.unsubscribe(sub)
                hub.info("test", "m4-after-unsub")
                await asyncio.sleep(0.02)
                self.assertTrue(q.empty())

            asyncio.run(_run())

            # Test log rotation capped at MAX_LOG_BACKUPS (5)
            with mock.patch.object(telemetry, "MAX_LOG_BYTES", 64):
                for i in range(18):
                    hub.info("rot", f"rotation-payload-{i:02d}-" + ("x" * 50))
            hub.close()
            rotated = sorted(fn for fn in os.listdir(self.log_dir) if fn.startswith("doubao2api.log"))
            self.assertIn("doubao2api.log", rotated)
            self.assertIn("doubao2api.log.1", rotated)
            self.assertNotIn("doubao2api.log.6", rotated)
        finally:
            hub.close()

    def test_cooldown_ladder_fetch_risk_decay_and_three_ok_reset(self) -> None:
        cd = telemetry.CooldownState(data_dir=self.data_dir)
        # Escalation ladder: 1x -> 3x -> 8x (bypass debounce by clearing _last_cooldown_trigger_at)
        d1 = cd.trigger_cooldown(60, "hit1", code=710022004)
        self.assertEqual(d1, 60.0)
        cd._last_cooldown_trigger_at = 0.0
        d2 = cd.trigger_cooldown(60, "hit2", code=710022004)
        self.assertEqual(d2, 180.0)
        cd._last_cooldown_trigger_at = 0.0
        d3 = cd.trigger_cooldown(60, "hit3", code=710022004)
        self.assertEqual(d3, 480.0)

        active, rem, reason = cd.is_cooling_down()
        self.assertTrue(active)
        self.assertGreater(rem, 0)
        self.assertEqual(reason, "hit3")

        # Require >= 3 consecutive successes to reset consecutive_risk_hits
        cd.record_success()
        cd.record_success()
        self.assertEqual(cd.cooldown_status()["consecutive_hits"], 3)
        cd.record_failure()  # resets consecutive_ok streak
        cd.record_success()
        cd.record_success()
        self.assertEqual(cd.cooldown_status()["consecutive_hits"], 3)
        cd.record_success()  # 3rd consecutive ok resets hits to 0
        self.assertEqual(cd.cooldown_status()["consecutive_hits"], 0)

        # Fetch risk exponential backoff: 1800 -> 3600 -> 7200 -> 14400
        now = time.time()
        with mock.patch("telemetry.time.time", return_value=now):
            u1 = cd.record_fetch_risk("r1")
            u2 = cd.record_fetch_risk("r2")
            u3 = cd.record_fetch_risk("r3")
            u4 = cd.record_fetch_risk("r4")
            self.assertAlmostEqual(u1 - now, 1800.0, delta=1.0)
            self.assertAlmostEqual(u2 - now, 3600.0, delta=1.0)
            self.assertAlmostEqual(u3 - now, 7200.0, delta=1.0)
            self.assertAlmostEqual(u4 - now, 14400.0, delta=1.0)
            self.assertAlmostEqual(cd.fetch_blocked_remaining(), 14400.0, delta=1.0)

        # 6-hour decay persisted across restart
        cd._consecutive_risk_hits = 4
        cd._last_risk_at = time.time() - (6 * 3600 + 60)
        cd._save_locked()
        cd_reloaded = telemetry.CooldownState(data_dir=self.data_dir)
        self.assertEqual(cd_reloaded.cooldown_status()["consecutive_hits"], 2)

    def test_request_tracker_flush_summary_truncation_and_reap(self) -> None:
        cd = telemetry.CooldownState(data_dir=self.data_dir)
        rt = telemetry.RequestTracker(data_dir=self.data_dir, cooldown_state=cd)
        long_prompt = "P" * 1500
        rt.start(req_id="req1", kind="image", model="seedream-5.5", backend="Seedream 5.5", prompt=long_prompt)
        rt.finish("req1", status="ok", http_status=200, transport="fetch", images_count=1)
        rt.flush()

        # Verify summary_only strips heavy fields while get_request returns them
        summary = rt.list_recent(limit=10, summary_only=True)
        self.assertEqual(len(summary), 1)
        self.assertNotIn("prompt_full", summary[0])
        self.assertNotIn("error_full", summary[0])

        detail = rt.get_request("req1")
        self.assertIsNotNone(detail)
        self.assertEqual(len(detail["prompt_full"]), telemetry.MAX_PERSISTED_PROMPT_CHARS)

        # Verify persisted compact JSON and truncation on disk
        with open(rt._recent_path, encoding="utf-8") as f:
            raw_txt = f.read()
        self.assertNotIn("\n  ", raw_txt)
        disk_items = json.loads(raw_txt)
        self.assertEqual(len(disk_items[0]["prompt_full"]), telemetry.MAX_PERSISTED_PROMPT_CHARS)

        # Stale active reaping
        rt.start(req_id="zombie1", kind="chat", model="doubao", backend="Doubao", prompt="stuck")
        rt._active["zombie1"]["started_at"] = time.time() - 900.0
        reaped = rt.reap_stale_active(max_age_s=600.0)
        self.assertEqual([r["id"] for r in reaped], ["zombie1"])
        self.assertEqual(reaped[0]["http_status"], 504)
        self.assertEqual(rt.snapshot()["active"], [])
        rt.flush()

    def test_usage_store_64_model_cap_and_free_work_req(self) -> None:
        us = telemetry.UsageStore(data_dir=self.data_dir)
        us.record(kind="image", model="seedream-5.5", ok=True, duration_s=1.2, images_count=3)
        us.record(kind="work", model="work", ok=True, duration_s=2.5, images_count=2, credits_est=25.4)
        for i in range(70):
            us.record(kind="chat", model=f"custom-model-{i}", ok=True, duration_s=0.5)
        us.flush()

        summary = us.summary(days=7)
        self.assertEqual(summary["totals"]["free_req"], 1)
        self.assertEqual(summary["totals"]["free_images"], 3)
        self.assertEqual(summary["totals"]["work_req"], 1)
        self.assertEqual(summary["totals"]["work_images"], 2)
        self.assertEqual(summary["today"]["free_req"], 1)
        self.assertEqual(summary["today"]["work_req"], 1)
        self.assertLessEqual(len(summary["models"]), telemetry.MAX_USAGE_MODELS)
        model_names = {m["model"] for m in summary["models"]}
        self.assertIn("other", model_names)


class TestDoubaoSession(unittest.TestCase):
    def test_decrypt_cookie_v10_v20_empty_value_and_bad_prefix(self) -> None:
        key = b"\x11" * 32
        nonce = b"\x22" * 12
        host = ".doubao.com"
        digest = hashlib.sha256(host.encode("utf-8")).digest()

        # v20 empty value with 32-byte host digest prefix -> ""
        enc_empty_v20 = b"v20" + nonce + AESGCM(key).encrypt(nonce, digest, None)
        self.assertEqual(doubao_session._decrypt_cookie(key, host, enc_empty_v20), "")

        # v10 non-empty value with 32-byte host digest prefix -> "abc123"
        enc_v10 = b"v10" + nonce + AESGCM(key).encrypt(nonce, digest + b"abc123", None)
        self.assertEqual(doubao_session._decrypt_cookie(key, host, enc_v10), "abc123")

        # Legacy v10 without prefix -> "plainval"
        enc_legacy = b"v10" + nonce + AESGCM(key).encrypt(nonce, b"plainval", None)
        self.assertEqual(doubao_session._decrypt_cookie(key, host, enc_legacy), "plainval")

        # Unknown prefix rejected
        with self.assertRaises(ValueError):
            doubao_session._decrypt_cookie(key, host, b"v99" + nonce + b"0123456789abcdef")

    def test_copy_sqlite_bundle_skips_shm_and_corrupt_falls_back_to_vss(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db2api_sess_") as tmp:
            src_dir = os.path.join(tmp, "Default", "Network")
            dst_dir = os.path.join(tmp, "dst")
            os.makedirs(src_dir, exist_ok=True)
            os.makedirs(dst_dir, exist_ok=True)

            db_src = os.path.join(src_dir, "Cookies")
            with open(db_src, "wb") as f:
                f.write(b"not-a-valid-sqlite-database")
            with open(db_src + "-wal", "wb") as f:
                f.write(b"wal-bytes")
            with open(db_src + "-shm", "wb") as f:
                f.write(b"shm-must-not-be-copied")

            def _fake_read(path: str) -> bytes:
                with open(path, "rb") as rf:
                    return rf.read()

            with mock.patch("doubao_session._read_file_shared", side_effect=_fake_read):
                copied = doubao_session._copy_sqlite_bundle(db_src, dst_dir)
                self.assertTrue(os.path.isfile(copied))
                self.assertTrue(os.path.isfile(copied + "-wal"))
                self.assertFalse(os.path.exists(copied + "-shm"))

            # Build a valid SQLite DB for the VSS fallback target
            vss_db = os.path.join(tmp, "vss_cookies.sqlite")
            con = sqlite3.connect(vss_db)
            con.execute("CREATE TABLE cookies (name TEXT)")
            con.commit()
            con.close()

            orig_copy = doubao_session._copy_sqlite_bundle

            def _fallback_copy(src: str, dest: str) -> str:
                if src.startswith(r"\\?\GLOBALROOT"):
                    out = os.path.join(dest, "Cookies")
                    with open(vss_db, "rb") as rf, open(out, "wb") as wf:
                        wf.write(rf.read())
                    return out
                return orig_copy(src, dest)

            with (
                mock.patch.object(doubao_session, "USER_DATA", tmp),
                mock.patch("doubao_session._read_file_shared", side_effect=_fake_read),
                mock.patch("doubao_session._copy_sqlite_bundle", side_effect=_fallback_copy),
                mock.patch("doubao_session._create_shadow_copy", return_value=(r"\\?\GLOBALROOT\Device\Shadow1", "{FAKE-ID}")) as m_vss,
            ):
                tdir, out_db, sid = doubao_session._snapshot_cookies_file("Default")
                try:
                    m_vss.assert_called_once()
                    self.assertEqual(sid, "{FAKE-ID}")
                    self.assertTrue(os.path.isfile(out_db))
                finally:
                    import shutil
                    shutil.rmtree(tdir, ignore_errors=True)

    def test_session_info_sessionid_ss_expiry_and_cli_masking(self) -> None:
        secret = "supersecret_sessionid_ss_value_987654321"
        past_exp = int(time.time()) - 3600
        sess_expired = {
            "cookies": {"sessionid_ss": secret},
            "host_cookies": [{
                "host": ".doubao.com",
                "name": "sessionid_ss",
                "value": secret,
                "expires": past_exp,
                "host_only": False,
            }],
            "source": "import",
        }
        info = doubao_session.session_info(sess_expired)
        self.assertTrue(info["has_sessionid"])
        self.assertEqual(info["sessionid_cookie"], "sessionid_ss")
        self.assertTrue(info["is_expired"])
        self.assertFalse(info["expiring_soon"])
        self.assertNotIn(secret, info["sessionid_masked"])
        self.assertIn("****", info["sessionid_masked"])

        # Expiring soon (< 24h)
        soon_exp = int(time.time()) + 3600
        sess_soon = {
            "cookies": {"sid_tt": secret},
            "host_cookies": [{"host": ".doubao.com", "name": "sid_tt", "value": secret, "expires": soon_exp}],
        }
        info_soon = doubao_session.session_info(sess_soon)
        self.assertFalse(info_soon["is_expired"])
        self.assertTrue(info_soon["expiring_soon"])

        # CLI _main() masks secrets in stdout
        with tempfile.TemporaryDirectory(prefix="db2api_cli_") as tmp:
            out_path = os.path.join(tmp, "out_session.json")
            buf = io.StringIO()
            with (
                mock.patch("doubao_session.extract_session", return_value=sess_soon),
                mock.patch("sys.argv", ["doubao_session.py", out_path]),
                mock.patch("sys.stdout", buf),
            ):
                rc = doubao_session._main()
            self.assertEqual(rc, 0)
            printed = buf.getvalue()
            self.assertNotIn(secret, printed)
            self.assertIn("****", printed)


if __name__ == "__main__":
    unittest.main()
