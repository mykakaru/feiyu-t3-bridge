"""Zero-LLM version board tests (owner DM & group intake, ledger concurrency, delivery)."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
from concurrent.futures import ThreadPoolExecutor
import json
import re
import unittest
from unittest.mock import patch

import business_queue as business
import chat_feedback
import private_bot_control
import request_flow
import test_agent_relay as fixtures
import version_board


SAMPLE_WATCH = {
    'snapshot_head_cl': 129319,
    'workspaces': {
        'dev1': {'pending_cl_count': 3, 'compile_band': '350-600'},
        'dev2': {'pending_cl_count': 3, 'compile_band': '350-600'},
    },
}

SAMPLE_LIVE = {
    'head': {'ok': True, 'head_cl': 129325, 'error': ''},
    'workspaces': {
        'dev1': {'ok': True, 'have_cl': 129322, 'opened_count': 7, 'error': ''},
        'dev2': {'ok': True, 'have_cl': 129322, 'opened_count': 37, 'error': ''},
    },
}


class VersionBoardTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.AgentRelayTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        business.initialize(self.root)

    def message(self, mid, text, **kw):
        self.fx.drop_msg(mid, text, **kw)
        business.reconcile(self.root)
        return business.key(mid)

    def receipt(self, cid, phase='first'):
        with business.db(self.root) as c:
            row = c.execute(
                'SELECT body FROM chat_receipts WHERE case_id=? AND phase=?',
                (cid, phase),
            ).fetchone()
            return row[0] if row else None

    def test_unauthorized_silently_swallowed_with_zero_agent_tasks(self):
        for mid, kw in [
            ('grp_colleague', dict(chattype='group', chat='wrkGroup1', sender='colleague_1', direct='@大肥鱼 【看版本】')),
            ('grp_nomention', dict(chattype='group', chat='wrkGroup1', direct='【看版本】')),
            ('stranger_dm', dict(sender='unknown')),
            ('mismatch_dm', dict(chat='other_chat')),
        ]:
            text = kw.pop('direct', '【看版本】')
            self.message(mid, text, **kw)
        self.assertFalse(version_board.process_pending(self.root))
        with business.db(self.root) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM cases WHERE mode='t3'").fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM chat_receipts').fetchone()[0], 0)

    def test_record_concurrent_and_full_vs_adhoc_baseline(self):
        def rec_dev1():
            return version_board.record_update(
                self.root,
                'dev1',
                target_cl=129305,
                synced_cl=129305,
                sync_status='partial',
                skipped_cls=['129285'],
                build_status='succeeded',
                build_summary='增量1244动作 0错误',
                source='morning_0810',
                scope='full',
                updated_at='2026-12-04T09:28:00+08:00',
            )

        def rec_dev2():
            return version_board.record_update(
                self.root,
                'dev2',
                target_cl=129305,
                synced_cl=129305,
                sync_status='ok',
                build_status='succeeded',
                build_summary='首轮317+恢复3动作 0错误',
                source='morning_0810',
                scope='full',
                updated_at='2026-12-04T09:28:00+08:00',
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(rec_dev1)
            f2 = pool.submit(rec_dev2)
            f1.result()
            f2.result()

        # Ad-hoc partial update on dev2 preserves latest_full while updating latest.
        version_board.record_update(
            self.root,
            'dev2',
            synced_cl=129320,
            sync_status='ok',
            source='adhoc_agent',
            scope='adhoc',
            note='临时同步动画资产',
            updated_at='2026-12-04T11:00:00+08:00',
        )
        ledger = version_board.read_ledger(self.root)
        self.assertEqual(ledger['workspaces']['dev1']['latest']['synced_cl'], 129305)
        self.assertEqual(ledger['workspaces']['dev1']['latest']['skipped_cls'], ['129285'])
        self.assertEqual(ledger['workspaces']['dev2']['latest']['synced_cl'], 129320)
        self.assertEqual(ledger['workspaces']['dev2']['latest_full']['synced_cl'], 129305)

        report = version_board.format_report(self.root, ledger, SAMPLE_LIVE, SAMPLE_WATCH, mode='detail')
        self.assertIn('仓库 HEAD: CL 129325', report)
        self.assertIn('跳过 CL 129285', report)
        self.assertIn('上次全库基线', report)
        self.assertIn('实时 #have 高于上次登记基线', report)
        self.assertIn('临时同步动画资产', report)
        self.assertIn('大编译台账（至 CL 129319）', report)

    def test_private_dm_live_cache_and_dual_bot_delivery(self):
        version_board.record_update(
            self.root, 'dev1', synced_cl=129305, target_cl=129305,
            sync_status='partial', skipped_cls=['129285'], source='morning_0810', scope='full',
        )

        cid_live = self.message('dm_live', '【看版本】', bot_channel='private_bot')
        cid_cache = self.message('dm_cache', '【看版本】快查', bot_channel='feiyu')

        with (
            patch.object(version_board, 'query_all_live_p4', return_value=SAMPLE_LIVE) as mock_live,
            patch.object(version_board, 'read_engine_watch_summary', return_value=SAMPLE_WATCH),
        ):
            self.assertTrue(version_board.process_pending(self.root))
            self.assertEqual(mock_live.call_count, 1)
            self.assertTrue(version_board.process_pending(self.root))
            # Cache mode must not call live P4 query.
            self.assertEqual(mock_live.call_count, 1)

        live_body = self.receipt(cid_live)
        cache_body = self.receipt(cid_cache)
        self.assertIn('#have 最高 CL 129322', live_body)
        self.assertIn('跳过 CL 129285', live_body)
        self.assertNotIn('#have 最高', cache_body)
        self.assertIn('仅读肥鱼桥概要', cache_body)

        sent_private = []
        sent_feiyu = []
        with (
            patch.object(chat_feedback, 'destination', return_value=fixtures.CLI_OWNER),
            patch.object(private_bot_control, 'status', return_value={'authenticated': True}),
            patch.object(
                private_bot_control, 'send_markdown',
                side_effect=lambda _r, _t, text: sent_private.append(text) or {'success': True, 'errcode': 0},
            ),
        ):
            self.assertTrue(chat_feedback.deliver_one(self.root, lambda *_a: {}, first_only=True))
            self.assertTrue(
                chat_feedback.deliver_one(
                    self.root,
                    lambda args: sent_feiyu.append(json.loads(args[-1])['markdown']['content']) or {'success': True},
                    first_only=True,
                )
            )
        self.assertEqual(len(sent_private), 1)
        self.assertEqual(len(sent_feiyu), 1)
        self.assertIn('【看版本】', sent_private[0])
        self.assertIn('仅读肥鱼桥概要', sent_feiyu[0])

    def test_owner_group_mention_delivery_has_no_local_paths(self):
        version_board.record_update(
            self.root,
            'dev1',
            synced_cl=129305,
            target_cl=129305,
            sync_status='partial',
            skipped_cls=['129285'],
            note='路径 C:/Example/Workspace 不应出现在群内',
            source='morning_0810',
            scope='full',
        )
        cid_grp = self.message(
            'grp_owner',
            '@大肥鱼 【看版本】',
            chattype='group',
            chat='wrk_fixture_group_14xxxx',
            bot_channel='feiyu',
        )
        with (
            patch.object(version_board, 'query_all_live_p4', return_value=SAMPLE_LIVE),
            patch.object(version_board, 'read_engine_watch_summary', return_value=SAMPLE_WATCH),
        ):
            self.assertTrue(version_board.process_pending(self.root))

        grp_body = self.receipt(cid_grp, phase=request_flow.ACK)
        self.assertIsNotNone(grp_body)
        self.assertNotRegex(grp_body, re.compile(r'[A-Za-z]:[\\/]'))
        self.assertIn('【看版本】', grp_body)

        sent_group = []

        def fake_call(args):
            if args[:4] == ['message', 'aibot', 'sessions', 'list']:
                return {'sessions': [{'chat_type': 'group', 'chat_id': 'wrk_fixture_group_14xxxx'}]}
            if args[:3] == ['message', 'aibot', 'send']:
                sent_group.append(args)
                return {'success': True}
            return {'user_id': 'U_FIXTURE_0001'}

        with patch.object(chat_feedback, 'destination', return_value=fixtures.CLI_OWNER):
            self.assertTrue(chat_feedback.deliver_one(self.root, fake_call, visible_group=lambda _c: True, first_only=True))
        self.assertEqual(len(sent_group), 1)
        payload = json.loads(sent_group[0][-1])
        self.assertEqual(payload['chat_id'], 'wrk_fixture_group_14xxxx')
        self.assertIn('【看版本】', payload['markdown']['content'])


if __name__ == '__main__':
    unittest.main()
