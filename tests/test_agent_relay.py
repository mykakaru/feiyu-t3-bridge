"""End-to-end and unit tests for Agent-to-Owner WeCom ask & reply relay."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import agent_relay
import business_queue as work
import chat_feedback
import clarifications
import group_relay
from identity import CLI_OWNER
import private_bot_control
import t3_client
import t3_dispatch

OWNER_WS = 'U_FIXTURE_0001'
OTHER_USER = 'Colleague999'

FAKE_CATALOG = {
    'providers': {
        'antigravity': {'id': 'antigravity', 'display_name': 'Antigravity', 'enabled': True},
    },
    'models': [
        {
            'provider': 'antigravity',
            'id': 'gemini-4-hydrogen',
            'label': 'Gemini 4 Hydrogen',
            'option_id': 'thought_level',
            'efforts': ['low', 'medium', 'high', 'xhigh'],
            'default': 'high',
            'service_tiers': [],
            'default_service_tier': None,
        },
        {
            'provider': 'antigravity',
            'id': 'gemini-4-neon',
            'label': 'Gemini 4 Neon',
            'option_id': 'thought_level',
            'efforts': ['low', 'medium', 'high', 'xhigh'],
            'default': 'xhigh',
            'service_tiers': [],
            'default_service_tier': None,
        },
    ],
}


class AgentRelayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tasks_root = self.root / 'tasks'
        self.tasks_root.mkdir()
        (self.root / 'queue').mkdir()
        (self.root / 'media-state').mkdir()
        self.put('business-migration.json', {'groups': [], 'historical_ids': []})
        self.put('request-flow.json', {'enabled_since_epoch': 1.0})
        self.put('identity_mapping.json', {
            'owner_ws_userids': [OWNER_WS],
            'verified_at': '2026-11-14T18:14:39.851745+00:00',
            'verification': 'authenticated ChatGPT owner confirmed this exact private message',
            'owner_confirmation': '是我发的',
            'correlated_msgid': 'seed-mid',
        })
        self.put('t3-bridge-config.json', {
            'version': 2,
            'enabled': True,
            'engine': 't3',
            't3_project_id': 'proj-feiyu-test',
            'tasks_root': str(self.tasks_root),
            'entry_model': {'provider': 'antigravity', 'model': 'gemini-4-hydrogen', 'effort': 'high'},
            'escalation_model': {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'xhigh'},
            'clarification_mode': 'strict',
        })
        self.enterContext(patch.object(t3_client, 'live_catalog', return_value=FAKE_CATALOG))
        self.enterContext(patch.object(
            t3_client,
            'server_status',
            return_value={'ok': True, 'reason': 'ready', 'port': 3773, 'pid': 1234, 'cli_exists': True, 'version': '0.1.10'},
        ))
        self.enterContext(patch.object(t3_dispatch, 'wake'))

    def put(self, name, obj):
        (self.root / name).write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')

    def drop_msg(self, mid, text, *, sender=OWNER_WS, chat=None, chattype='single', quotes=None, attachments=None, ts=None, bot_channel='private_bot', msgtype='text'):
        parts = [{'type': 'text', 'text': text}] if text else []
        for q in (quotes or []):
            parts.append({'type': 'text', 'text': q, 'quoted': True})
        row = {
            'msgid': mid,
            'bot_channel': bot_channel,
            'received_at': work.utc(ts) if ts is not None else work.utc(),
            'chattype': chattype,
            'sender': sender,
            'chatid': chat or sender,
            'msgtype': msgtype,
            'delivery': 'pending',
            'parts': parts,
            'attachments': attachments or [],
        }
        self.put('queue/' + hashlib.sha256(mid.encode()).hexdigest() + '.json', row)
        return row

    def test_checkpoint_history_selection_and_attachment_delivery(self):
        tid = 'mcp:checkpoint-case'
        image = self.root / '候选.png'
        image.write_bytes(b'fixture-png')
        cards = []
        def capture(root, target, text, **kwargs):
            cards.append(text)
            return {'success': True, 'errcode': 0, 'req_id': f'checkpoint-{len(cards)}'}
        with patch.object(private_bot_control, 'send_markdown', side_effect=capture), \
             patch.object(private_bot_control, 'send_file', return_value={'success': True}) as send_file:
            for opts in [('提交','搁置'),('新一轮','其他')]:
                result = private_bot_control.ask_owner(self.root, tid, '下一步？', checkpoint=True, options=opts, attach=[image])
                self.assertTrue(result['registered'])
                self.assertIn('[B] '+opts[1], cards[-1])
                send_file.assert_called_with(self.root, OWNER_WS, image.resolve(), media_type='image')
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'archived': False}}), \
             patch.object(t3_client, 'send_message', return_value={'exit_code':0,'thread_id':tid}) as forward:
            for i, (reply, want) in enumerate([('A','A（提交）'), ('选B','B（搁置）'), ('2','B（搁置）'), ('A，顺便复查','A（提交），顺便复查')]):
                self.drop_msg(f'answer-{i}',reply,quotes=[cards[0]])
                work.reconcile(self.root)
                self.assertIn('【主人回复原文】\n主人选择：'+want, forward.call_args.args[2])
        with work.db(self.root) as c:
            self.assertEqual(json.loads(c.execute('SELECT options_json FROM agent_outbound_asks ORDER BY id').fetchone()[0]), ['提交','搁置'])

    def test_private_bot_rendered_checkpoint_repeated_quotes(self):
        fixture = Path(__file__).with_name('test_fixtures') / 'private_bot_checkpoint_25.json'
        card = json.loads(fixture.read_text(encoding='utf-8'))
        def register(body, options, **kwargs):
            return agent_relay.register_ask(
                self.root, thread_id=card['thread_id'], session_code=card['session_code'],
                chatid=OWNER_WS, body=body, options=options, **kwargs)['id']

        ask_id = register(card['body'], card['options'])
        other = card['body'].replace(card['options'][0], '新一轮选项')
        register(other, ['新一轮选项', *card['options'][1:]])
        register(card['body'], ['另一渠道'], bot_channel='feiyu')
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'archived': False}}), \
             patch.object(t3_client, 'send_message', return_value={'exit_code': 0}) as send:
            for reply in card['replies']:
                self.drop_msg(reply['mid'], reply['text'], quotes=[card['quote']])
            work.reconcile(self.root)
            work.reconcile(self.root)
            self.assertEqual(send.call_count, 2)
        with work.db(self.root) as c:
            rows = c.execute('SELECT mid, ask_id, thread_id, reply_text FROM agent_relay_forwards')
            self.assertEqual(set(map(tuple, rows)), {
                (r['mid'], ask_id, card['thread_id'], r['text']) for r in card['replies']
            })

        short = card['quote'].split('[A]')[0].rstrip() + '…'
        for quotes, expected in (
            ([card['quote'], card['quote']], ask_id),
            ([short, card['quote']], ask_id),
            ([card['quote'], short], ask_id),
            ([short], 'ambiguous_checkpoint'),
            ([card['quote'], other], 'ambiguous_checkpoint'),
            ([other, card['quote']], 'ambiguous_checkpoint'),
            ([card['quote'].replace('A-E8E1', 'A-0000')], 'unknown_checkpoint'),
        ):
            with self.subTest(expected=expected), work.db(self.root) as c:
                raw = self.drop_msg('check', '1', quotes=quotes)
                result = agent_relay.match_reply(c, self.root, work.summarize(self.root, raw))
                self.assertEqual(result.get('error', result.get('ask_id')), expected)
                if expected == ask_id:
                    self.assertIn(card['options'][0], result['reply_text'])

    def test_rendered_checkpoint_retransmission_and_channel_scope(self):
        body = '断点确认\n### 1. 核对结果\n> 引用说明 [详情](https://example.com/a)\n- 查看 <font color="info">SM_Ladder_01</font>\n[A] 是\n[B] 否'
        args = dict(thread_id='th-repeat', body=body, chatid=OWNER_WS, options=['是', '否'])
        agent_relay.register_ask(self.root, **args)
        latest = agent_relay.register_ask(self.root, **args)
        rendered_quote = '断点确认\r\n1. 核对结果\r\n引用说明 详情\r\n· 查看 SMLadder01\r\n[A] 是\r\n[B] 否'
        prefix = '断点确认\r\n1. 核对结果\r\n引用说明 详情\r\n· 查看 SMLadder01…'
        with work.db(self.root) as c:
            for quote in (rendered_quote, prefix):
                for channel, expected in [('private_bot', latest['id']), ('feiyu', 'unknown_checkpoint')]:
                    raw = self.drop_msg('resend', 'B', quotes=[quote], bot_channel=channel)
                    result = agent_relay.match_reply(c, self.root, work.summarize(self.root, raw))
                    self.assertEqual(result.get('error', result.get('ask_id')), expected)

    def test_checkpoint_footer_fallback_and_truncated_non_checkpoint_quote(self):
        body = (
            '断点确认\n| 列1 | 列2 |\n| --- | --- |\n| 值A | 值B |\n'
            '[A] 提交\n[B] 保留\n\n'
            '—— 来自 Agent〔A-99CC〕· 表格测试 | threadId: th-table-99'
        )
        reg = agent_relay.register_ask(
            self.root, thread_id='th-table-99', session_code='A-99CC', title='表格测试',
            body=body, chatid=OWNER_WS, options=['提交', '保留'],
        )
        # Simulate unexpected WeCom table flattening while footer remains intact
        flat_quote = '断点确认\n列1 列2 值A 值B\n[A] 提交\n[B] 保留\n—— 来自 Agent〔A-99CC〕· 表格测试 | threadId: th-table-99'
        tampered_quote = flat_quote.replace('A-99CC', 'A-0000')
        # Non-checkpoint long ask truncated with ellipsis before footer
        long_body = '### 进度汇报\n- 已完成 **AS_Test_01** 验证，结果见 [链接](https://example.com) 并等待后续指示。'
        long_reg = agent_relay.register_ask(
            self.root, thread_id='th-long-88', session_code='A-88BB',
            body=long_body, chatid=OWNER_WS,
        )
        trunc_quote = '进度汇报\n· 已完成 ASTest01 验证，结果见 链接…'
        with work.db(self.root) as c:
            r_ok = agent_relay.match_reply(c, self.root, work.summarize(self.root, self.drop_msg('tbl', '1', quotes=[flat_quote])))
            self.assertEqual(r_ok.get('ask_id'), reg['id'])
            self.assertIn('提交', r_ok['reply_text'])
            r_bad = agent_relay.match_reply(c, self.root, work.summarize(self.root, self.drop_msg('tbl2', '1', quotes=[tampered_quote])))
            self.assertEqual(r_bad.get('error'), 'unknown_checkpoint')
            r_trunc = agent_relay.match_reply(c, self.root, work.summarize(self.root, self.drop_msg('tr', '收到', quotes=[trunc_quote])))
            self.assertEqual(r_trunc.get('ask_id'), long_reg['id'])

    def test_clarification_quote_round_and_conflicts(self):
        item = {'bot_channel': 'private_bot', 'chatid': OWNER_WS, 'sender': OWNER_WS, 'chattype': 'single'}
        rows = [dict(qid='Q-1234', case_id='w_0000001'), dict(qid='Q-5678', case_id='w_0000002')]
        cards = [f"断点确认〔{row['case_id'][-7:]}〕（编号 {row['qid']}）" for row in rows]
        stale = cards[0].replace('Q-1234', 'Q-9999')
        with patch.object(clarifications, '_open_clarifications_for_intake', return_value=rows):
            for quotes, expected in [([cards[0]] * 2, 'quote_qid'), (cards, 'conflicting_quotes'),
                                     ([stale], None), ([stale, cards[0]], 'conflicting_quotes'),
                                     ([cards[0], '断点确认\n另一个 Agent 问题'], 'conflicting_quotes')]:
                row, _, kind = clarifications._match_open_target(None, item, '1', quotes)
                self.assertEqual(kind, expected)
                self.assertEqual(row, rows[0] if expected == 'quote_qid' else None)

    def test_render_collision_and_mixed_agent_quotes(self):
        for body in ['断点确认\n选 SM_01？', '断点确认\n选 SM01？', '确认普通问题甲', '确认普通问题乙']:
            agent_relay.register_ask(self.root, thread_id='th-1234', body=body, chatid=OWNER_WS)
        for quotes, expected in [
            (['断点确认\n选 SM01？'], 'ambiguous_checkpoint'),
            (['确认普通问题甲', '确认普通问题乙'], 'conflicting_quotes'),
            (['确认普通问题甲'] * 2, 'quote_registered_body'),
        ]:
            with work.db(self.root) as c:
                raw = self.drop_msg('mixed', '好的', quotes=quotes)
                hit = agent_relay.match_reply(c, self.root, work.summarize(self.root, raw))
                self.assertEqual(hit.get('error', hit.get('match_kind')), expected)

    def test_checkpoint_migration_preserves_historical_asks_and_matches_only_unique_prefix(self):
        with work.db(self.root, True) as c:
            agent_relay.install(c)
            c.execute("ALTER TABLE agent_outbound_asks DROP COLUMN options_json")
            c.execute("""INSERT INTO agent_outbound_asks(req_id,session_code,thread_id,chatid,body,body_sha256,created_at)
                         VALUES ('old','A-0123','thread-old','owner','original','sha',1)""")
            agent_relay.install(c)
            agent_relay.install(c)
            self.assertEqual(c.execute("SELECT options_json FROM agent_outbound_asks WHERE req_id='old'").fetchone()[0],'[]')
        bodies = []
        with patch.object(private_bot_control,'send_markdown',side_effect=lambda r,t,b,**kw: (bodies.append(b) or {'success':True})):
            for opts in [['选甲','选乙'],['新版本甲','新版本乙']]:
                private_bot_control.ask_owner(self.root,'th-1234','用哪个？',options=opts)
        for quote,expected in [(bodies[0].split('——')[0].rstrip(),'主人选择：B（选乙）'),('断点确认\n用哪个？','ambiguous_checkpoint')]:
            raw = self.drop_msg('match','2',quotes=[quote])
            with work.db(self.root) as c:
                result = agent_relay.match_reply(c,self.root,work.summarize(self.root,raw))
                self.assertEqual(result.get('error',result.get('reply_text')),expected)

    def test_checkpoint_bundle_preflight_and_feiyu_cli(self):
        import bridge_control
        from private_files import WECOM_FILE_MAX_BYTES
        video = self.root/'大视频.mp4'
        with video.open('wb') as f:
            f.truncate(WECOM_FILE_MAX_BYTES+1)
        with patch.object(private_bot_control,'send_file') as send, patch.object(private_bot_control,'send_markdown') as card:
            res = private_bot_control.ask_owner(self.root,'th-check','查看',attach=[video],options=['通过'])
            self.assertFalse(res['success'])
            self.assertIn('视频',res['errmsg'])
            send.assert_not_called()
            card.assert_not_called()
        small = self.root/'对比.png'
        small.write_bytes(b'fixture')
        with patch.object(bridge_control, 'send_owner_file', return_value={'success': True}) as files, \
             patch.object(bridge_control, 'send_owner_markdown', return_value={'success': True}) as markdown:
            res = bridge_control.ask_owner(self.root, 'th-check', '选择方向', attach=[small], options=['放大','保持'])
            self.assertTrue(res['registered'])
            self.assertIn('[B] 保持',markdown.call_args.args[1])
            files.assert_called_once()
        for script, action in [('private_bot_control.py','send-file'),('bridge_control.py','ask'),('private_bot_control.py','ask')]:
            args = [sys.executable,str(Path(private_bot_control.__file__).with_name(script)),action,'--root',str(self.root),
                    '--attach',str(small),'--dry-run']
            if action=='ask':
                args += ['--thread-id','th-test','--text','选一个','--checkpoint','--option','候选甲','--option','候选乙']
            res=json.loads(subprocess.run(args, capture_output=True,encoding='utf-8',check=True).stdout)
            self.assertTrue(res['success'])
            if action=='ask':
                self.assertIn('[B] 候选乙',res['text'])

    def test_outbound_ask_cli_multiline_chinese_quotes_and_reuse_session_code(self):
        tid = 'mcp:ebb0d9b2-b598-4c60-815b-3f7f55ad8672'
        msg_file = self.root / 'ask.txt'
        msg_body = '【空手 Loco 二轮研究 · 需要拍板】\nQ1 “新动捕缺口”怎么处理？\nA 补录\nB 改编合成'
        msg_file.write_text(msg_body, encoding='utf-8')

        # 1. Dry-run via CLI using --text-file (PowerShell-safe)
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(private_bot_control.__file__).with_name('private_bot_control.py')),
                'ask',
                '--root', str(self.root),
                '--thread-id', tid,
                '--title', '空手 Loco 二轮研究',
                '--text-file', str(msg_file),
                '--dry-run',
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        dry = json.loads(proc.stdout)
        self.assertTrue(dry['success'])
        self.assertTrue(dry['dry_run'])
        self.assertRegex(dry['session_code'], r'^A-[0-9A-F]{4}$')
        self.assertIn('“新动捕缺口”', dry['text'])
        self.assertTrue(dry['text'].endswith(f'—— 来自 Agent〔{dry["session_code"]}〕· 空手 Loco 二轮研究 | threadId: {tid}'))

        # 2. Real ask_owner with mocked send_markdown -> registers mapping & reuses session code on 2nd ask
        sent_payloads = []

        def fake_send(root, chatid, text, *, timeout=25.0):
            sent_payloads.append((chatid, text))
            return {'success': True, 'errcode': 0, 'errmsg': 'ok', 'req_id': f'pb_test_{len(sent_payloads)}', 'ws_req_id': f'ws_{len(sent_payloads)}'}

        with patch.object(private_bot_control, 'send_markdown', side_effect=fake_send):
            res1 = private_bot_control.ask_owner(self.root, tid, msg_body, title='空手 Loco 二轮研究')
            res2 = private_bot_control.ask_owner(self.root, tid, '第二轮补充问题')

        self.assertTrue(res1['success'])
        self.assertTrue(res1['registered'])
        self.assertEqual(res1['session_code'], res2['session_code'])
        self.assertEqual(sent_payloads[0][0], OWNER_WS)
        self.assertIn(f'threadId: {tid}', sent_payloads[0][1])

        with work.db(self.root) as c:
            rows = c.execute('SELECT * FROM agent_outbound_asks ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['req_id'], 'pb_test_1')
        self.assertEqual(rows[0]['thread_id'], tid)
        self.assertEqual(rows[1]['session_code'], res1['session_code'])

    def test_quote_reply_routes_to_origin_thread_and_sends_short_receipt(self):
        tid = 'mcp:ebb0d9b2-b598-4c60-815b-3f7f55ad8672'
        sent_texts = []

        def fake_pb_send(root, chatid, text, *, timeout=25.0):
            sent_texts.append((chatid, text))
            return {'success': True, 'errcode': 0, 'errmsg': 'ok', 'req_id': f'pb_r_{len(sent_texts)}'}

        with patch.object(private_bot_control, 'send_markdown', side_effect=fake_pb_send):
            ask = private_bot_control.ask_owner(
                self.root,
                tid,
                '【空手 Loco 二轮研究】\nQ1 选 A 还是 B？\nQ2 停步怎么落？',
                title='空手 Loco 二轮研究',
            )
        asked_wire_text = sent_texts[0][1]
        code = ask['session_code']

        # Owner quotes the Agent-ask message in private_bot chat
        owner_reply = 'Q1 选 A，Q2 统一落回标准 Idle01，先按这个来。'
        self.drop_msg('m_quote_1', owner_reply, quotes=[asked_wire_text], bot_channel='private_bot')

        forwarded_calls = []

        def fake_show(root, thread_id, **kwargs):
            return {'thread': {'threadId': thread_id, 'archived': False, 'status': 'completed'}}

        def fake_t3_send(root, thread_id, message, *, wait=True, timeout=None, runner=None):
            forwarded_calls.append({'thread_id': thread_id, 'message': message, 'wait': wait})
            return {'exit_code': 0, 'thread_id': thread_id, 'run_id': 'run:test:13', 'status': 'queued', 'reply': ''}

        with patch.object(t3_client, 'show_thread', side_effect=fake_show), \
             patch.object(t3_client, 'send_message', side_effect=fake_t3_send):
            work.reconcile(self.root)

        # Must forward to the exact original thread with wait=False (queues cleanly)
        self.assertEqual(len(forwarded_calls), 1)
        self.assertEqual(forwarded_calls[0]['thread_id'], tid)
        self.assertFalse(forwarded_calls[0]['wait'])
        self.assertIn(owner_reply, forwarded_calls[0]['message'])
        self.assertIn('Q1 选 A 还是 B', forwarded_calls[0]['message'])
        self.assertIn(code, forwarded_calls[0]['message'])

        # Must NOT create any new Feiyu T3 job
        if (self.root / 'local-tasks.sqlite3').is_file():
            with t3_dispatch.db(self.root) as tc:
                self.assertEqual(tc.execute('SELECT COUNT(*) FROM t3_jobs').fetchone()[0], 0)

        # Receipt delivered via private_bot says 已转交原 Agent〔A-XXXX〕
        delivered_receipts = []
        with patch.object(private_bot_control, 'status', return_value={'authenticated': True, 'running': True}), \
             patch.object(private_bot_control, 'send_markdown', side_effect=lambda r, ch, txt, **kw: (delivered_receipts.append((ch, txt)), {'success': True, 'errcode': 0})[1]):
            chat_feedback.deliver_one(self.root, lambda args: {'success': True}, first_only=True)

        self.assertEqual(len(delivered_receipts), 1)
        self.assertEqual(delivered_receipts[0][0], OWNER_WS)
        self.assertIn(f'已转交原 Agent〔{code}〕', delivered_receipts[0][1])
        self.assertIn(f'会话ID：{tid}', delivered_receipts[0][1])

        # Quoting the forwarded receipt itself continues targeted append, while 【新任务】 opens a new task
        receipt_body = delivered_receipts[0][1]
        forwarded_calls.clear()
        with patch.object(t3_client, 'show_thread', side_effect=fake_show), \
             patch.object(t3_client, 'send_message', side_effect=fake_t3_send):
            self.drop_msg('m_quote_receipt_follow', '再补一条：顺便检查根骨骼高度', quotes=[receipt_body], bot_channel='private_bot')
            work.reconcile(self.root)
        self.assertEqual(len(forwarded_calls), 1)
        self.assertEqual(forwarded_calls[0]['thread_id'], tid)
        self.assertIn('顺便检查根骨骼高度', forwarded_calls[0]['message'])

        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            self.drop_msg('m_quote_receipt_new', '【新任务】把刚才那个结果整理成一页总结', quotes=[receipt_body], bot_channel='private_bot')
            work.reconcile(self.root)
            mock_show.assert_not_called()
            mock_send.assert_not_called()
        with t3_dispatch.db(self.root) as tc:
            self.assertEqual(tc.execute('SELECT COUNT(*) FROM t3_jobs').fetchone()[0], 1)

    def test_direct_session_code_and_thread_id_reply_routing(self):
        tid = 'mcp:11111111-2222-3333-4444-555555555555'
        reg = agent_relay.register_ask(
            self.root,
            thread_id=tid,
            body='请问方案 A 和 B 选哪个？',
            chatid=OWNER_WS,
            title='方案确认',
            req_id='pb_direct_1',
        )
        code = reg['session_code']

        self.drop_msg('m_code_1', f'{code} 选方案 B，明天再补测试。')
        self.drop_msg('m_cmd_1', f'【回复 {code}】再补一条：把日志一并保留。')
        self.drop_msg('m_tid_1', f'threadId: {tid} 收到，按这个继续。')

        sent = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r1'})[1]):
            work.reconcile(self.root)

        self.assertEqual(len(sent), 3)
        self.assertTrue(all(t == tid for t, _ in sent))
        self.assertIn('选方案 B，明天再补测试。', sent[0][1])
        self.assertIn('再补一条：把日志一并保留。', sent[1][1])
        self.assertIn('收到，按这个继续。', sent[2][1])

    def test_archived_or_missing_thread_falls_back_to_new_task_with_notice(self):
        tid_arch = 'mcp:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        tid_miss = 'mcp:99999999-8888-7777-6666-555555555555'
        reg_arch = agent_relay.register_ask(self.root, thread_id=tid_arch, body='原问题1', chatid=OWNER_WS, req_id='pb_arch')
        reg_miss = agent_relay.register_ask(self.root, thread_id=tid_miss, body='原问题2', chatid=OWNER_WS, req_id='pb_miss')

        q_arch = f'原问题1\n\n—— 来自 Agent〔{reg_arch["session_code"]}〕 threadId: {tid_arch}'
        q_miss = f'原问题2\n\n—— 来自 Agent〔{reg_miss["session_code"]}〕 threadId: {tid_miss}'
        self.drop_msg('m_arch_reply', '帮我按方案 A 继续做一下', quotes=[q_arch])
        self.drop_msg('m_miss_reply', '帮我按方案 B 继续做一下', quotes=[q_miss])

        def fake_show(root, thread_id, **kwargs):
            if thread_id == tid_arch:
                return {'thread': {'threadId': thread_id, 'archived': True, 'status': 'completed'}}
            raise RuntimeError('t3_thread_show_failed_1')

        with patch.object(t3_client, 'show_thread', side_effect=fake_show), \
             patch.object(t3_client, 'send_message') as mock_send:
            work.reconcile(self.root)
            mock_send.assert_not_called()

        # Both fell back to normal T3 new tasks!
        with t3_dispatch.db(self.root) as tc:
            jobs = tc.execute('SELECT msgid, state FROM t3_jobs').fetchall()
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(j['state'] == 'queued' for j in jobs))

        # Check receipts include the clear fallback explanation
        receipts = []
        with patch.object(private_bot_control, 'status', return_value={'authenticated': True, 'running': True}), \
             patch.object(private_bot_control, 'send_markdown', side_effect=lambda r, ch, txt, **kw: (receipts.append(txt), {'success': True, 'errcode': 0})[1]):
            while chat_feedback.deliver_one(self.root, lambda args: {'success': True}, first_only=True):
                pass
        joined = '\n'.join(receipts)
        self.assertIn(f'原 Agent〔{reg_arch["session_code"]}〕原线程已归档，已自动转为新任务办理', joined)
        self.assertIn(f'原 Agent〔{reg_miss["session_code"]}〕原线程不存在，已自动转为新任务办理', joined)

    def test_security_non_owner_and_group_never_forwarded(self):
        tid = 'mcp:12345678-1234-1234-1234-1234567890ab'
        reg = agent_relay.register_ask(self.root, thread_id=tid, body='内部问题', chatid=OWNER_WS, req_id='pb_sec')
        q = f'内部问题\n\n—— 来自 Agent〔{reg["session_code"]}〕 threadId: {tid}'

        # Colleague single chat & group chat attempts
        self.drop_msg('m_colleague_single', '我也来回复选A', sender=OTHER_USER, chat=OTHER_USER, chattype='single', quotes=[q])
        self.drop_msg('m_owner_group', f'@大肥鱼 {reg["session_code"]} 群里测试', sender=OWNER_WS, chat='wrkGroup12345678', chattype='group', quotes=[q], bot_channel='feiyu')

        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            work.reconcile(self.root)
            mock_show.assert_not_called()
            mock_send.assert_not_called()

    def test_compat_feiyu_completion_quote_and_session_lookup_not_hijacked(self):
        # 1. Quoting a Feiyu 办理结果〔xxxxxxx〕 that ends with 会话ID：mcp:... MUST open a new task (NOT relay)
        feiyu_result_quote = (
            '办理结果〔2d35ee6〕\n已完成群友秒推卡片忽略功能。\n\n---\n'
            '会话ID：mcp:2caa4323-2a02-49d5-bec8-f8902fd4e145'
        )
        self.drop_msg('m_feiyu_q', '那是不是也可以直接引用写直回', quotes=[feiyu_result_quote])

        # 2. Asking a new agent to read an archived session ID MUST open a new task (NOT relay)
        self.drop_msg('m_lookup', '请查一下会话ID mcp:2caa4323-2a02-49d5-bec8-f8902fd4e145 之前聊了什么并总结')

        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            work.reconcile(self.root)
            mock_show.assert_not_called()
            mock_send.assert_not_called()

        with t3_dispatch.db(self.root) as tc:
            self.assertEqual(tc.execute('SELECT COUNT(*) FROM t3_jobs').fetchone()[0], 2)

    def test_compat_open_clarification_and_group_draft_yield_to_quoted_agent_ask(self):
        work.initialize(self.root)
        # Seed an open Feiyu clarification Q-XXXX and an open group draft D-XXXX
        self.drop_msg('m_seed_work', '先建个任务')
        work.reconcile(self.root)
        seed_cid = work.key('m_seed_work')
        with work.db(self.root, True) as c:
            clarifications.open_question(
                c, seed_cid, thread_id='mcp:seed-clar', chat=OWNER_WS, sender=OWNER_WS,
                origin='agent_gate', reason='测试追问', questions=[{'question': '选哪个', 'options': ['A', 'B']}],
                bot_channel='private_bot',
            )
            group_relay.create_draft(
                c, case_id=seed_cid, bot_channel='private_bot',
                owner_chat=OWNER_WS, owner_sender=OWNER_WS,
                target_chat_id='wrkTestGroup99999', target_chat_name='测试群',
                body='测试草稿正文', state='pending_confirm',
            )

        tid = 'mcp:77777777-6666-5555-4444-333333333333'
        reg = agent_relay.register_ask(self.root, thread_id=tid, body='请确认发还是不发 / 选A还是B', chatid=OWNER_WS, req_id='pb_prio')
        q = f'请确认发还是不发 / 选A还是B\n\n—— 来自 Agent〔{reg["session_code"]}〕 threadId: {tid}'

        # Reply "A" quoting the Agent-ask must go to the Agent, NOT the open Q-XXXX clarification!
        self.drop_msg('m_reply_short_a', 'A', quotes=[q])
        # Reply "发" quoting the Agent-ask must go to the Agent, NOT approve the unrelated D-XXXX draft!
        self.drop_msg('m_reply_short_fa', '发', quotes=[q])

        sent = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r2'})[1]):
            work.reconcile(self.root)

        self.assertEqual(len(sent), 2)
        self.assertTrue(all(t == tid for t, _ in sent))
        # Verify the unrelated clarification and draft are STILL untouched/open!
        with work.db(self.root) as c:
            self.assertTrue(clarifications.has_open(c, seed_cid))
            draft = c.execute("SELECT state FROM group_drafts WHERE case_id=?", (seed_cid,)).fetchone()
            self.assertEqual(draft['state'], 'pending_confirm')

    def test_transient_t3_server_outage_defers_then_succeeds(self):
        tid = 'mcp:55555555-4444-3333-2222-111111111111'
        reg = agent_relay.register_ask(self.root, thread_id=tid, body='临时断连测试', chatid=OWNER_WS, req_id='pb_out')
        q = f'临时断连测试\n\n—— 来自 Agent〔{reg["session_code"]}〕 threadId: {tid}'
        self.drop_msg('m_outage', '同意继续', quotes=[q], ts=1000.0)

        with patch.object(t3_client, 'server_status', return_value={'ok': False, 'reason': 'server_port_unreachable'}):
            work.reconcile(self.root, now=1001.0)

        with work.db(self.root) as c:
            fwd = c.execute('SELECT state, attempts, due FROM agent_relay_forwards WHERE mid=?', ('m_outage',)).fetchone()
        self.assertEqual(fwd['state'], 'pending')
        self.assertEqual(fwd['attempts'], 1)
        self.assertGreater(fwd['due'], 1001.0)

        sent = []
        with patch.object(t3_client, 'server_status', return_value={'ok': True, 'reason': 'ready'}), \
             patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r3'})[1]):
            work.reconcile(self.root, now=fwd['due'] + 1.0)

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], tid)

    def test_auto_env_thread_id_for_private_bot_and_feiyu_and_session_id_quote(self):
        import os
        import bridge_control

        tid = '3b9f1111-2222-3333-4444-555566667777'
        env = dict(os.environ, T3CODE_THREAD_ID=tid)

        # 1. private_bot_control.py send without --thread-id auto-attaches T3CODE_THREAD_ID
        pb_proc = subprocess.run(
            [
                sys.executable,
                str(Path(private_bot_control.__file__).with_name('private_bot_control.py')),
                'send',
                '--root', str(self.root),
                '--text', '本地线程通过克劳德汇报进度',
                '--dry-run',
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        pb_dry = json.loads(pb_proc.stdout)
        self.assertTrue(pb_dry['success'])
        self.assertEqual(pb_dry['thread_id'], tid)
        self.assertIn(f'threadId: {tid}', pb_dry['text'])

        # 2. bridge_control.py send without --thread-id auto-attaches T3CODE_THREAD_ID for Feiyu
        fy_proc = subprocess.run(
            [
                sys.executable,
                str(Path(private_bot_control.__file__).with_name('bridge_control.py')),
                'send',
                '--root', str(self.root),
                '--text', '本地线程通过大肥鱼汇报进度',
                '--dry-run',
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
        fy_dry = json.loads(fy_proc.stdout)
        self.assertTrue(fy_dry['success'])
        self.assertEqual(fy_dry['bot_channel'], 'feiyu')
        self.assertEqual(fy_dry['thread_id'], tid)
        self.assertIn(f'threadId: {tid}', fy_dry['text'])

        # 3. bridge_control.ask_owner sends via wecom-cli, registers bot_channel='feiyu', and Feiyu reply routes back
        cli_calls = []

        def fake_cli(args):
            cli_calls.append(args)
            if args[:2] == ['identity', 'whoami']:
                return {'extra_identity_context': f'授权真人用户身份：\n名字：测试\nID：{CLI_OWNER}\n'}
            return {'success': True, 'errcode': 0}

        ask = bridge_control.ask_owner(self.root, tid, '请看大肥鱼这边的确认项', title='本地Feiyu线程', call=fake_cli)
        self.assertTrue(ask['success'])
        self.assertTrue(ask['registered'])
        self.assertEqual(ask['bot_channel'], 'feiyu')
        sent_json = json.loads(cli_calls[1][4])
        sent_body = sent_json['markdown']['content']
        self.assertIn(f'threadId: {tid}', sent_body)

        # Verify --no-thread-id opts out cleanly
        opt_out_proc = subprocess.run(
            [
                sys.executable,
                str(Path(private_bot_control.__file__).with_name('private_bot_control.py')),
                'ask',
                '--root', str(self.root),
                '--text', '无ID测试',
                '--no-thread-id',
                '--dry-run',
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding='utf-8',
        )
        self.assertEqual(opt_out_proc.returncode, 1)
        self.assertEqual(json.loads(opt_out_proc.stdout)['errmsg'], 'invalid_thread_id')

        self.drop_msg('m_feiyu_reply', '大肥鱼这边也确认按A做', quotes=[sent_body], bot_channel='feiyu')
        # Also verify quoting a manual message with 会话ID：<tid> (no 7-digit prefix) routes cleanly
        self.drop_msg('m_session_id_reply', '按这个继续', quotes=[f'汇报完成\n\n会话ID：{tid}'], bot_channel='private_bot')

        forwarded = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (forwarded.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r4'})[1]):
            work.reconcile(self.root)

        self.assertEqual(len(forwarded), 2)
        self.assertEqual(forwarded[0][0], tid)
        self.assertIn('经大肥鱼自动转交', forwarded[0][1])
        self.assertEqual(forwarded[1][0], tid)
        self.assertIn('按这个继续', forwarded[1][1])

    def test_bracketed_agent_refs_open_new_task_or_route_only_to_unbracketed_target(self):
        import ambiguity_gate

        tid_a = 'mcp:aaaa1111-1111-4111-8111-111111111111'
        tid_b = 'mcp:bbbb2222-2222-4222-8222-222222222222'
        tid_c = '9ac1dccd-e93f-41a4-8ceb-8927428b57d2'
        tid_d = 'mcp:dddd4444-4444-4444-8444-444444444444'

        reg_a = agent_relay.register_ask(self.root, thread_id=tid_a, body='条件上下文A', chatid=OWNER_WS, title='任务A', req_id='req_a')
        reg_b = agent_relay.register_ask(self.root, thread_id=tid_b, body='推送上下文B', chatid=OWNER_WS, title='任务B', req_id='req_b')
        reg_d = agent_relay.register_ask(self.root, thread_id=tid_d, body='执行者D', chatid=OWNER_WS, title='任务D', req_id='req_d')
        code_a, code_b, code_d = reg_a['session_code'], reg_b['session_code'], reg_d['session_code']

        # 1. Only bracketed references (no D) -> MUST open a new task and inject reference guidance
        msg_new = f'去看看（{code_a}）和({tid_c})，帮我总结下一步方案'
        self.drop_msg('m_bracket_new', msg_new)
        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            work.reconcile(self.root)
            mock_show.assert_not_called()
            mock_send.assert_not_called()

        with t3_dispatch.db(self.root) as tc:
            jobs = tc.execute('SELECT msgid, context_json FROM t3_jobs ORDER BY created').fetchall()
        self.assertEqual(len(jobs), 1)
        ctx = json.loads(jobs[0]['context_json'])
        refs = ctx['manifest'].get('referenced_agents') or []
        self.assertEqual([r['ref'] for r in refs], [code_a, tid_c])
        self.assertEqual(refs[0]['thread_id'], tid_a)
        prompt = ambiguity_gate.build_triage_prompt(self.root, ctx, FAKE_CATALOG['models'][1])
        self.assertIn('【括号内引用的参考 Agent 会话（非当前执行目标）】', prompt)
        self.assertIn(tid_a, prompt)
        self.assertIn('t3_thread_read', prompt)

        # 2. Multiple bracketed refs + explicit agentid=D -> routes ONLY to D, keeps full text + ref guide
        msg_assign = (
            f'你去（{code_a}）里找条件，推给（{code_b}），顺便把结果告知（{tid_c}），'
            f'但最后要在D做 agentid＝{code_d}'
        )
        # 3. Multiple bracketed refs + bare thrown short code D
        msg_bare_code = f'参考（{code_a}）和({code_b})，最终交给 {code_d} 处理'
        # 4. Bracketed refs + bare thrown UUID (no agentid= prefix)
        tid_uuid_d = 'f1234567-89ab-4def-8123-456789abcdef'
        msg_bare_uuid = f'去看看（{code_a}），最后在 {tid_uuid_d} 做'

        self.drop_msg('m_assign_d', msg_assign)
        self.drop_msg('m_bare_d', msg_bare_code)
        self.drop_msg('m_uuid_d', msg_bare_uuid)

        forwarded = []
        with patch.object(t3_client, 'show_thread', side_effect=lambda r, t, **kw: {'thread': {'threadId': t, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (forwarded.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r_d'})[1]):
            work.reconcile(self.root)

        self.assertEqual(len(forwarded), 3)
        self.assertEqual(forwarded[0][0], tid_d)
        self.assertIn(f'推给（{code_b}）', forwarded[0][1])
        self.assertIn(tid_a, forwarded[0][1])
        self.assertIn(tid_b, forwarded[0][1])
        self.assertIn(tid_c, forwarded[0][1])
        self.assertEqual(forwarded[1][0], tid_d)
        self.assertEqual(forwarded[2][0], tid_uuid_d)
        self.assertIn(tid_a, forwarded[2][1])

        # 5. Ordinary Chinese parentheses and URLs inside parens must never be stripped or misread
        self.drop_msg('m_norm_parens', f'{code_a}（刚才那个，推荐）选方案B')
        self.drop_msg('m_url_parens', '请看链接(https://example.com/threads/9ac1dccd-e93f-41a4-8ceb-8927428b57d2)总结（第1版）')
        with work.db(self.root) as c:
            hit_norm = agent_relay.match_reply(c, self.root, work.summarize(self.root, json.loads((self.root / 'queue' / (hashlib.sha256(b'm_norm_parens').hexdigest() + '.json')).read_text(encoding='utf-8'))))
            self.assertIsNotNone(hit_norm)
            self.assertEqual(hit_norm['thread_id'], tid_a)
            self.assertEqual(agent_relay.extract_bracketed_agent_refs('请看链接(https://example.com/threads/9ac1dccd-e93f-41a4-8ceb-8927428b57d2)总结（第1版）'), [])
            hit_url = agent_relay.match_reply(c, self.root, work.summarize(self.root, json.loads((self.root / 'queue' / (hashlib.sha256(b'm_url_parens').hexdigest() + '.json')).read_text(encoding='utf-8'))))
            self.assertIsNone(hit_url)

    def test_quoted_session_checkpoint_and_cold_relay_shortcuts(self):
        tid = 'mcp:99999999-9999-9999-9999-999999999999'
        quoted_card = f'上次研究先到这里。\n\n会话ID：{tid}'

        # 1. Quoting a message carrying 会话ID and replying "出检查点" injects CHECKPOINT_INSTRUCTION
        self.drop_msg('m_ckpt_quote', '出检查点', quotes=[quoted_card])
        forwarded = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (forwarded.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r1'})[1]):
            work.reconcile(self.root)
            agent_relay.process_pending(self.root)
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(forwarded[0][0], tid)
        self.assertIn(agent_relay.CHECKPOINT_INSTRUCTION, forwarded[0][1])

        # 2. Quoting a message carrying 会话ID and replying "新开：从检查点接力" opens new task with cold distillation prompt
        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            self.drop_msg('m_cold_quote', '新开：从检查点接力', quotes=[quoted_card])
            work.reconcile(self.root)
            mock_show.assert_not_called()
            mock_send.assert_not_called()
        cid = work.key('m_cold_quote')
        with work.db(self.root) as c:
            row = c.execute('SELECT mode, category FROM cases WHERE id=?', (cid,)).fetchone()
            self.assertEqual((row['mode'], row['category']), ('t3', 'work'))
            members = work.members(c, cid)
            self.assertIn(f'（{tid}）', members[0]['direct'])
            self.assertIn('checkpoint-template.md', members[0]['direct'])


if __name__ == '__main__':
    unittest.main()
