"""Isolated tray preflight tests, with no WeCom input or network calls."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import desktop_video_delivery as d


class DesktopVideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clip = self.root / "review.mp4"
        self.clip.write_bytes(b"fixture")
        self.args = SimpleNamespace(action="send", group="【AI视频验收群】", file=str(self.clip),
                                    verify_only=False, dry_run=False, timeout=2)

    def config(self, data):
        (self.root / "t3-bridge-config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_group_exact(self):
        self.assertEqual(d.validate(self.root, self.args.group, self.clip)[0], d.DEFAULT_GROUP)
        for group in ("XAI视频验收群", "AI视频验收群2", "ＡＩ视频验收群", "【AI视频验收群", "AI丨视频验收群"):
            with self.subTest(group=group), self.assertRaisesRegex(d.Issue, "not_whitelisted"):
                d.validate(self.root, group, self.clip)

    def test_config_fails_closed(self):
        for value in ([], "not a list", None):
            self.config({"desktop_video_whitelist": value})
            with self.assertRaises(d.Issue):
                d.validate(self.root, self.args.group, self.clip)
        self.config({"desktop_video_timeout_seconds": -3})
        with self.assertRaisesRegex(d.Issue,"invalid_config"):
            d.settings(self.root)

    def test_file_bounds(self):
        empty = self.root / "empty.mov"
        empty.touch()
        for path in (empty, self.root / "missing.mkv", self.root / "photo.png", self.root, Path("relative.mp4")):
            with self.subTest(path=path), self.assertRaises(d.Issue):
                d.video(path)

    def test_reparse(self):
        link = self.root / "link.mp4"
        try:
            link.symlink_to(self.clip)
        except OSError:
            self.skipTest("OS did not permit a symlink")
        with self.assertRaisesRegex(d.Issue, "reparse"):
            d.video(link)

    def test_dry_run_has_no_queue(self):
        self.args.dry_run = True
        result = d.submit(self.root, self.args)
        self.assertTrue(result["ok"])
        self.assertFalse(result["sent"])
        self.assertFalse((self.root / d.QUEUE).exists())

    def make_request(self, **overrides):
        rid = uuid.uuid4().hex
        request = d.queue(self.root) / (rid + ".request.json")
        data = dict(id=rid, mode="send", group=d.DEFAULT_GROUP, video=d.video(self.clip), expires=time.time()+10)
        d.atomic(request, dict(data, **overrides))
        return request

    def test_execute_revalidates(self):
        path = self.make_request()
        self.config({"desktop_video_whitelist":[]})
        with patch.object(d, "probe", side_effect=AssertionError), patch.object(d, "send_via_helper", side_effect=AssertionError):
            self.assertEqual(d.execute(self.root, path)["code"], "group_not_whitelisted")

    def test_file_changed_and_expiry(self):
        path = self.make_request()
        self.clip.write_bytes(b"replaced fixture")
        with patch.object(d, "probe", side_effect=AssertionError), patch.object(d, "send_via_helper", side_effect=AssertionError):
            self.assertEqual(d.execute(self.root, path)["code"], "file_changed")
            self.assertEqual(d.execute(self.root, self.make_request(expires=0))["code"], "request_expired")

    def test_wrong_queue_path(self):
        with self.assertRaisesRegex(d.Issue, "invalid_request"):
            d.execute(self.root, self.root / (uuid.uuid4().hex+".request.json"))

    def test_verify_and_disabled_send(self):
        with patch.object(d, "probe", return_value={"code": "probe_ok", "visual_reference_group": d.DEFAULT_GROUP, "verification_method": "winrt_ocr"}):
            good = d.execute(self.root, self.make_request(mode="verify"))
            self.assertTrue(good["ok"])
            self.assertFalse(good["sent"])
            self.assertEqual(good["verification"], "winrt_ocr")
            self.config({"desktop_video_send_enabled": False})
            denied = d.execute(self.root, self.make_request(case_id="w_fixture"))
            self.assertFalse(denied["ok"])
            self.assertFalse(denied["sent"])
            self.assertTrue(denied["fallback_recommended"])
            self.assertEqual(denied["code"], "send_not_enabled")
            self.assertEqual(denied["case_id"], "w_fixture")

    def test_send_verified_and_fallback_codes(self):
        with patch.object(d, "send_via_helper", return_value={"code": "sent_verified", "sent": True, "verification_method": "winrt_ocr"}):
            ok = d.execute(self.root, self.make_request(case_id="w_fixture"))
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["sent"])
            self.assertFalse(ok["fallback_recommended"])
            self.assertEqual(ok["code"], "sent_verified")
            self.assertEqual(ok["verification"], "winrt_ocr")
        with patch.object(d, "send_via_helper", return_value={"code": "active_chat_mismatch", "sent": False}):
            miss = d.execute(self.root, self.make_request())
            self.assertFalse(miss["ok"])
            self.assertFalse(miss["sent"])
            self.assertTrue(miss["fallback_recommended"])
            self.assertEqual(miss["code"], "active_chat_mismatch")
        with patch.object(d, "send_via_helper", return_value={"code": "workstation_locked", "sent": False}):
            locked = d.execute(self.root, self.make_request())
            self.assertFalse(locked["ok"])
            self.assertFalse(locked["sent"])
            self.assertFalse(locked["fallback_recommended"])
            self.assertEqual(locked["code"], "workstation_locked")

    def test_other_header_fails_even_for_verify(self):
        with patch.object(d, "probe", return_value={"code": "probe_ok", "visual_reference_group": "AI视频验收群2"}):
            self.assertEqual(d.execute(self.root, self.make_request(mode="verify"))["code"], "active_chat_mismatch")

    def test_no_replay_of_consumed_request(self):
        path = self.make_request(mode="probe")
        with patch.object(d, "probe", return_value={"code": "probe_ok"}) as probe:
            d.execute(self.root, path)
            with self.assertRaisesRegex(d.Issue, "already_claimed"):
                d.execute(self.root, path)
            probe.assert_called_once()

    def test_updater_protects_private_evidence(self):
        import bridge_updater as u
        for key in ("desktop-title-reference.local.json", "desktop-delivery-history.jsonl",
                    "desktop-delivery-queue/x.py"):
            self.assertFalse(u.is_safe_source_relpath(key))

    def test_probe_codes(self):
        for code in ("wxwork_not_running", "wxwork_not_logged_in", "workstation_locked", "probe_ok"):
            with self.subTest(code=code), patch.object(d, "probe", return_value={"code": code}):
                result = d.execute(self.root, self.make_request(mode="verify"))
                self.assertFalse(result["ok"])
                self.assertFalse(result["sent"])
                self.assertEqual(result["code"], "chat_title_unavailable" if code == "probe_ok" else code)

    def test_round_trip(self):
        worker = []
        def wake():
            req, = (self.root / d.QUEUE).glob("*.request.json")
            child = threading.Thread(target=d.execute, args=(self.root, req))
            child.start()
            worker.append(child)
        self.args.action = "probe"
        with patch.object(d, "signal", wake), patch.object(d, "probe", return_value={"code":"probe_ok"}):
            r = d.submit(self.root, self.args)
            worker[0].join()
        self.assertTrue(r["ok"])
        self.assertFalse(r["sent"])
        self.assertEqual(len(list((self.root / d.QUEUE).iterdir())), 1)
        self.assertEqual(json.loads((self.root / "desktop-delivery-history.jsonl").read_text())["id"], r["id"])
