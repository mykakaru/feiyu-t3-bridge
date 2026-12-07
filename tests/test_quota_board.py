"""Zero-LLM quota board tests (owner DM intake, parsing, caching, dual-bot delivery)."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
from datetime import datetime, timezone
import json
import time
import unittest
from unittest.mock import patch

import business_queue as business
import chat_feedback
import private_bot_control
import quota_board
import t3_client
import test_agent_relay as fixtures


SAMPLE_ZH_GEMINI = """Gemini
发起新对话
Ultra
用量限额
ULTRA

方案的用量限额决定你在一段时间内可享受的 Gemini 用量。高级模型和功能可能会消耗更多额度。了解详情

刚刚更新

当前用量
info
已使用 1%
重置时间：18:53
每周限额
重置时间：12月3日17:53
已使用 0%
"""

SAMPLE_EN_GEMINI = """Gemini
Usage limits
PRO
Current usage
24% used
Resets at 21:30
Weekly limit
Resets Dec 4, 9:30 PM
12% used
"""


class QuotaBoardTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.AgentRelayTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        self.home = self.root / 't3'
        (self.home / 'caches').mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.object(t3_client, 't3_home', return_value=self.home))
        business.initialize(self.root)

    def message(self, mid, text, **kw):
        self.fx.drop_msg(mid, text, **kw)
        business.reconcile(self.root)
        return business.key(mid)

    def receipt(self, cid):
        with business.db(self.root) as c:
            row = c.execute("SELECT body FROM chat_receipts WHERE case_id=? AND phase='first'", (cid,)).fetchone()
            return row[0] if row else None

    def write_codex_cache(self):
        data = {
            'displayName': 'Codex',
            'auth': {'status': 'authenticated', 'label': 'ChatGPT Pro 200 Subscription'},
            'usageLimits': {
                'checkedAt': '2026-11-27T08:07:05.599Z',
                'windows': [{
                    'id': 'primary',
                    'kind': 'weekly',
                    'label': 'Weekly',
                    'usedPercent': 11,
                    'resetsAt': '2026-12-03T12:46:02.000Z',
                }],
                'resetCredits': {
                    'availableCount': 3,
                    'nextExpiresAt': '2026-12-01T22:40:33.000Z',
                },
            },
        }
        (self.home / 'caches' / 'codex.json').write_text(json.dumps(data), encoding='utf-8')

    def test_parse_gemini_zh_en_and_needs_login(self):
        zh = quota_board.parse_gemini_usage_text(SAMPLE_ZH_GEMINI, 'https://gemini.google.com/usage')
        self.assertEqual(zh['status'], 'ok')
        self.assertEqual(zh['plan'], 'ULTRA')
        self.assertEqual(zh['current']['used_percent'], 1.0)
        self.assertEqual(zh['current']['resets_text'], '18:53')
        self.assertEqual(zh['weekly']['used_percent'], 0.0)
        self.assertEqual(zh['weekly']['resets_text'], '12月3日17:53')

        en = quota_board.parse_gemini_usage_text(SAMPLE_EN_GEMINI, 'https://gemini.google.com/usage')
        self.assertEqual(en['status'], 'ok')
        self.assertEqual(en['plan'], 'PRO')
        self.assertEqual(en['current']['used_percent'], 24.0)
        self.assertEqual(en['weekly']['used_percent'], 12.0)

        login = quota_board.parse_gemini_usage_text('Sign in to continue', 'https://accounts.google.com/v3/signin')
        self.assertEqual(login['status'], 'needs_login')

    def test_owner_only_isolation_and_no_agent_task(self):
        for mid, kw in [
            ('grp', dict(chattype='group', chat='group')),
            ('stranger', dict(sender='unknown')),
            ('mismatch', dict(chat='other')),
        ]:
            self.message(mid, '【看额度】', **kw)
        self.assertFalse(quota_board.process_pending(self.root))
        with business.db(self.root) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM cases WHERE mode='t3'").fetchone()[0], 0)

    def test_show_refresh_login_and_dual_bot_delivery(self):
        self.write_codex_cache()
        now_ts = time.time()
        (self.root / 'quota-relay-status.json').write_text(
            json.dumps({'cooldowns': {'antigravity:gemini': {'until': now_ts + 3600}, 'codex': {'until': now_ts - 10}}}),
            encoding='utf-8',
        )
        fake_gemini = {
            'status': 'ok',
            'plan': 'ULTRA',
            'current': {'used_percent': 1.0, 'resets_text': '18:53'},
            'weekly': {'used_percent': 0.0, 'resets_text': '12月3日17:53'},
            'from_cache': False,
        }
        for channel in ('private_bot', 'feiyu'):
            sent = []
            cid = self.message('q-' + channel, '【看额度】', bot_channel=channel)
            with patch.object(quota_board, 'fetch_gemini_web_quota', return_value=fake_gemini) as fetch:
                self.assertTrue(quota_board.process_pending(self.root))
                fetch.assert_called_once_with(self.root, force=False)
            body = self.receipt(cid)
            self.assertIn('Gemini（网页端 · ULTRA）', body)
            self.assertIn('已用 1%（剩 99%） · 重置 18:53', body)
            self.assertIn('已用 0%（剩 100%） · 重置 12月3日17:53', body)
            self.assertIn('Codex（ChatGPT Pro 200）', body)
            self.assertIn('Weekly：已用 11%（剩 89%）', body)
            self.assertIn('重置卡：可用 3 张', body)
            self.assertIn('antigravity:gemini 冷却至', body)
            self.assertNotIn('codex 冷却至', body)

            def call(args):
                self.assertEqual(channel, 'feiyu')
                sent.append(json.loads(args[-1])['markdown']['content'])
                return {'success': True}

            with patch.object(chat_feedback, 'destination', return_value=fixtures.CLI_OWNER), \
                 patch.object(private_bot_control, 'status', return_value={'authenticated': True}), \
                 patch.object(private_bot_control, 'send_markdown', side_effect=lambda root, chat, text: (sent.append(text) or {'success': True})) as pb:
                self.assertTrue(chat_feedback.deliver_one(self.root, call))
                self.assertEqual(sent, [body])
                self.assertEqual(pb.called, channel == 'private_bot')

        cid_refresh = self.message('q-refresh', '【看额度】刷新')
        with patch.object(quota_board, 'fetch_gemini_web_quota', return_value=fake_gemini) as fetch:
            self.assertTrue(quota_board.process_pending(self.root))
            fetch.assert_called_once_with(self.root, force=True)
        self.assertIn('Gemini（网页端 · ULTRA）', self.receipt(cid_refresh))

        cid_login = self.message('q-login', '【看额度】登录')
        with patch.object(quota_board, 'launch_login_browser', return_value=(True, '已打开独立登录窗口')) as login_fn:
            self.assertTrue(quota_board.process_pending(self.root))
            login_fn.assert_called_once_with(self.root)
        self.assertIn('已打开独立登录窗口', self.receipt(cid_login))

    def test_needs_login_still_shows_codex(self):
        self.write_codex_cache()
        cid = self.message('q-nologin', '【看额度】')
        with patch.object(quota_board, 'fetch_gemini_web_quota', return_value={'status': 'needs_login'}):
            self.assertTrue(quota_board.process_pending(self.root))
        body = self.receipt(cid)
        self.assertIn('尚未登录 Google', body)
        self.assertIn('【看额度】登录', body)
        self.assertIn('Weekly：已用 11%（剩 89%）', body)


if __name__ == '__main__':
    unittest.main()
