"""Owner DM intake -> frozen letter -> durable command -> receipt (all transports mocked)."""
from contextlib import closing
import hashlib
import json
import sqlite3
import time
import unittest
from unittest.mock import patch

import agent_relay
import business_queue as business
import chat_feedback
import clarifications
import private_bot_control
import status_board as board
import t3_client
import t3_dispatch
import test_agent_relay as fixtures


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.AgentRelayTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        self.home = self.root / 't3'
        self.enterContext(patch.object(t3_client, 't3_home', return_value=self.home))
        business.initialize(self.root)

    def message(self, mid, text, **kw):
        self.fx.drop_msg(mid, text, **kw)
        business.reconcile(self.root)
        return business.key(mid)

    def receipt(self, cid):
        with business.db(self.root) as c:
            return c.execute("SELECT body FROM chat_receipts WHERE case_id=? AND phase='first'", (cid,)).fetchone()[0]

    def create_projection(self):
        path = self.home/'userdata/statev2.sqlite'
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as c:
            c.executescript("""
              CREATE TABLE projection_projects(project_id,title,archived_at,deleted_at);
              INSERT INTO projection_projects VALUES('p','个人项目',NULL,NULL),('f','肥鱼',NULL,NULL),('x','旧项目',1,NULL);
              CREATE TABLE orchestration_v2_projection_threads(thread_id,title,project_id,updated_at,payload_json,archived_at,deleted_at);
              CREATE TABLE orchestration_v2_projection_runs(thread_id,ordinal,run_id,status,payload_json,completed_at);
              CREATE TABLE orchestration_v2_projection_runtime_requests(thread_id,status);
              INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('id2','pending');
            """)
            for i in range(36):
                tid = 'thread:delegated-task:x' if i == 35 else 'id'+str(i)
                meta = {'modelSelection': {'model': 'fixture'}}
                if i == 30:
                    meta['lineage'] = {'relationshipToParent': 'subagent'}
                if i == 31:
                    meta['settledOverride'] = 'settled'
                c.execute('INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)',
                          (tid, '工作 '+str(i), 'x' if i == 32 else 'p' if i%2 else 'f',
                           business.utc(time.time() - (100000 if i == 29 else i)), json.dumps(meta),
                           1 if i == 33 else None, 1 if i == 34 else None))
                c.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,NULL)',
                          (tid, 1, tid+':run', 'failed' if i == 1 else 'running' if i == 0 else 'completed', '{}'))
            c.commit()

    def test_projection_limits_filters_and_pending(self):
        self.create_projection()
        header, rows = board.collect(self.root, '')
        self.assertIn('重槽 0/4 · 轻槽 0/8 · 排队 0', header)
        self.assertEqual(len(rows), 12)
        self.assertEqual([r['thread_id'] for r in rows[:3]], ['id1', 'id2', 'id0'])
        self.assertEqual(len(board.collect(self.root, 'all')[1]), 26)
        self.assertEqual(len(board.collect(self.root, '待处理')[1]), 2)
        with closing(sqlite3.connect(self.home/'userdata/statev2.sqlite')) as c:
            c.execute("DELETE FROM orchestration_v2_projection_threads WHERE CAST(substr(thread_id,3) AS INT) BETWEEN 3 AND 28")
            c.commit()
        self.assertEqual({r['thread_id'] for r in board.collect(self.root, '全部')[1]}, {'id0','id1','id2','id29'})
        self.assertNotIn('id29', [r['thread_id'] for r in board.collect(self.root, '')[1]])

    def test_owner_only_no_group_or_other_channel_and_frozen_slots(self):
        self.create_projection()
        for mid, kw in [('g',dict(chattype='group',chat='group')),('n',dict(sender='unknown')),
                        ('mismatch',dict(chat='other'))]:
            self.message(mid,'【看状态】',**kw)
        self.assertFalse(board.process_pending(self.root))
        cid = self.message('board','【看状态】 pending！')
        self.assertTrue(board.process_pending(self.root))
        body = self.receipt(cid)
        with business.db(self.root) as c:
            row = c.execute('SELECT * FROM status_boards').fetchone()
            self.assertEqual(row['body_sha256'], hashlib.sha256(body.encode()).hexdigest())
            self.assertEqual(row['bot_channel'], 'private_bot')
            self.assertEqual(c.execute('SELECT thread_id FROM status_board_items ORDER BY slot').fetchall()[0][0], 'id1')
        self.message('wrong','A 归档',quotes=[body],bot_channel='feiyu')
        self.message('plain','A 继续按方案2做')
        self.assertFalse(board.process_pending(self.root))
        with closing(sqlite3.connect(self.home/'userdata/statev2.sqlite')) as c:
            c.execute("UPDATE orchestration_v2_projection_runs SET status='running' WHERE thread_id='id1'")
            c.commit()
        self.message('newboard','【看状态】pending')
        board.process_pending(self.root)
        target = self.message('action','归档 A B',quotes=[body])
        def archive(root, tid):
            with business.db(root, True) as conn:
                self.assertTrue(conn.in_transaction)
            return {'ok':True}
        with patch.object(t3_client,'show_thread',return_value={'thread':{'archived':False}}), \
             patch.object(t3_client,'archive_thread',side_effect=archive) as rpc:
            self.assertTrue(board.process_pending(self.root))
            self.assertTrue(board.process_pending(self.root))
            self.assertFalse(board.process_pending(self.root))
            self.assertEqual([c.args[1] for c in rpc.call_args_list], ['id1','id2'])
        self.assertIn('[B] 已归档',self.receipt(target))

    def test_empty_fallback_and_feiyu_queue_cancel(self):
        task = self.message('work','请整理当前里程碑的验收要求',bot_channel='feiyu')
        cid = self.message('board','【看状态】',bot_channel='feiyu')
        board.process_pending(self.root)
        body = self.receipt(cid)
        self.assertIn('状态库缺失',body)
        self.assertIn('排队 1',body)
        control = self.message('cancel','停掉 A',bot_channel='feiyu',quotes=[body[:45]])
        board.process_pending(self.root)
        self.assertIn('已取消',self.receipt(control))
        with t3_dispatch.db(self.root) as c:
            self.assertEqual(c.execute('SELECT state FROM t3_jobs WHERE msgid=?',(task,)).fetchone()[0], 'cancelled')

    def test_board_delivery_uses_requesting_bot_for_both_board_and_reply(self):
        for channel in ('feiyu','private_bot'):
            sent = []
            cid = self.message('board-'+channel,'【看状态】',bot_channel=channel)
            board.process_pending(self.root)
            def call(args):
                self.assertEqual(channel,'feiyu')
                sent.append(json.loads(args[-1])['markdown']['content'])
                return {'success': True}
            with patch.object(chat_feedback,'destination',return_value=fixtures.CLI_OWNER), \
                 patch.object(private_bot_control,'status',return_value={'authenticated':True}), \
                 patch.object(private_bot_control,'send_markdown',side_effect=lambda root,chat,text: (sent.append(text) or {'success':True})) as pb:
                self.assertTrue(chat_feedback.deliver_one(self.root,call))
                self.assertEqual(sent,[self.receipt(cid)])
                self.assertEqual(pb.called,channel=='private_bot')
                self.message('invalid-'+channel,'Z 取消',quotes=sent,bot_channel=channel)
                self.assertTrue(chat_feedback.deliver_one(self.root,call))
                self.assertIn('有效字母',sent[-1])

    def test_ambiguous_prefix_and_interrupted_dispatch_do_not_replay(self):
        self.create_projection()
        for mid in ['board1','board2']:
            cid = self.message(mid,'【看状态】')
            board.process_pending(self.root)
        full = self.receipt(cid)
        receipt = self.message('ambiguous','A 归档', quotes=[full[:45]])
        self.assertIn('有效字母',self.receipt(receipt))
        cid = self.message('interrupted','A 归档',quotes=[full])
        with business.db(self.root,True) as c:
            c.execute("UPDATE status_board_commands SET state='working',started=0 WHERE cid=?", (cid,))
        with patch.object(t3_client,'archive_thread') as archive:
            board.process_pending(self.root)
            self.assertFalse(board.process_pending(self.root))
            archive.assert_not_called()
        self.assertIn('不确定',self.receipt(cid))

    def test_control_verbs(self):
        for text, slots, verb in [('A 继续按方案2做','A','send'),('A: hello','A','send'),('给 A 发：按计划','A','send'),
                                  ('A I agree','A','send'),('A、B 先别提交','AB','send'),('A settle','A','settle'),('结算 A','A','settle'),
                                  ('停掉 A','A','cancel'),('A 进度','A','detail'),('A、B 归档','AB','archive')]:
            with self.subTest(text=text):
                s,v,_ = board.parse_control(text)
                self.assertEqual((''.join(s),v),(slots,verb))

    def test_remote_controls_details_unavailable_and_real_interrupt_schema(self):
        self.create_projection()
        body_id = self.message('board','【看状态】')
        board.process_pending(self.root)
        body = self.receipt(body_id)
        with patch.object(t3_client,'show_thread',return_value={'thread':{'threadId':'id0'}}) as show, \
             patch.object(t3_client,'inspect_thread_runtime',return_value={'run_id':'r','run_status':'running','assistant_text':'进行中'}), \
             patch.object(t3_client,'_ws_rpc_call',return_value={'_tag':'Success'}) as rpc, \
             patch.object(t3_client,'send_message',return_value={'exit_code':0}) as send:
            for n,cmd,want in [(1,'C 状态','进行中'),(2,'C 停下','已请求中断'),(3,'C 继续','已转交 [C]'),(4,'C settle','已结算')]:
                cid = self.message(str(n),cmd,quotes=[body])
                board.process_pending(self.root)
                self.assertIn(want,self.receipt(cid))
            method, payload = rpc.call_args_list[0].args[1:]
            self.assertEqual((method,payload['type'],payload['threadId'],payload['runId']),
                             ('orchestration.dispatchCommand','run.interrupt','id0','r'))
            send.assert_called_once_with(self.root,'id0','继续',wait=False)
            show.return_value = {'thread':{'archived':True}}
            cid = self.message('gone','C 继续',quotes=[body])
            board.process_pending(self.root)
            self.assertIn('新任务',self.receipt(cid))
            send.assert_called_once()

    def test_open_question_routes_back_to_case(self):
        task = self.message('work','请整理版本范围')
        with business.db(self.root, True) as c:
            qid,_ = clarifications.open_question(c,task,thread_id='th',chat=fixtures.OWNER_WS,sender=fixtures.OWNER_WS,
                origin='test',reason='候选',questions=['选哪个'],checkpoint=True,checkpoint_stage='对比')
        with t3_dispatch.db(self.root) as c:
            c.execute("UPDATE t3_jobs SET state='awaiting_clarification',t3_thread_id='th' WHERE msgid=?", (task,))
        cid = self.message('board','【看状态】')
        board.process_pending(self.root)
        cid = self.message('answer','A 按方案2做',quotes=[self.receipt(cid)])
        with patch.object(t3_client,'send_message') as send:
            board.process_pending(self.root)
            send.assert_not_called()
        self.assertIn(qid,self.receipt(cid))
        with business.db(self.root) as c:
            self.assertEqual(tuple(c.execute('SELECT state,answer_text FROM clarifications').fetchone()),('answered','按方案2做'))

    def test_send_receipt_carries_session_id_for_followup_or_new_task(self):
        self.create_projection()
        tid_a = 'mcp:11111111-1111-1111-1111-111111111111'
        tid_b = 'mcp:22222222-2222-2222-2222-222222222222'
        tid_c = 'mcp:33333333-3333-3333-3333-333333333333'
        with closing(sqlite3.connect(self.home / 'userdata/statev2.sqlite')) as c:
            now_iso = business.utc(time.time() + 10)
            for idx, (tid, status) in enumerate([(tid_a, 'failed'), (tid_b, 'failed'), (tid_c, 'failed')]):
                c.execute(
                    'INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)',
                    (tid, f'MCP任务 {idx}', 'p', business.utc(time.time() + 30 - idx), json.dumps({'modelSelection': {'model': 'fixture'}}), None, None),
                )
                c.execute(
                    'INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,NULL)',
                    (tid, 1, tid + ':run', status, '{}'),
                )
            c.commit()
        board_id = self.message('board_r', '【看状态】')
        board.process_pending(self.root)
        board_body = self.receipt(board_id)

        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid_c, 'archived': False}}), \
             patch.object(t3_client, 'send_message', return_value={'exit_code': 0}) as send:
            fwd_cid = self.message('send_c', 'C 继续', quotes=[board_body])
            board.process_pending(self.root)
        fwd_receipt = self.receipt(fwd_cid)
        self.assertIn(f'[C] 已转交 [C] · 会话ID：{tid_c}', fwd_receipt)

        # 1. Quoting the forwarded receipt with plain text -> targeted append to tid_c
        sent = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid_c, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r_follow'})[1]):
            follow_cid = self.message('follow_c', '顺便把日志等级改成 debug', quotes=[fwd_receipt])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], tid_c)
            self.assertIn('顺便把日志等级改成 debug', sent[0][1])
            follow_receipt = self.receipt(follow_cid)
            self.assertIn(f'会话ID：{tid_c}', follow_receipt)

        # 2. Quoting the forwarded receipt with 【新任务】 or 新开： -> opens new T3 task carrying quoted context
        with patch.object(t3_client, 'show_thread') as mock_show, \
             patch.object(t3_client, 'send_message') as mock_send:
            new1 = self.message('new_c1', '【新任务】总结刚才这个会话的改动', quotes=[fwd_receipt])
            new2 = self.message('new_c2', '新开：另起一个对比实验', quotes=[fwd_receipt])
            mock_show.assert_not_called()
            mock_send.assert_not_called()
        import request_flow
        with business.db(self.root) as c:
            ack1 = request_flow.ack_text(c, c.execute('SELECT * FROM cases WHERE id=?', (new1,)).fetchone())
            ack2 = request_flow.ack_text(c, c.execute('SELECT * FROM cases WHERE id=?', (new2,)).fetchone())
        self.assertIn(f'已携引用会话 {tid_c} 上下文按新任务办理', ack1)
        self.assertIn(f'已携引用会话 {tid_c} 上下文按新任务办理', ack2)
        with t3_dispatch.db(self.root) as tc:
            self.assertEqual(tc.execute('SELECT COUNT(*) FROM t3_jobs').fetchone()[0], 2)

        # 3. Multi-slot forward receipt requires explicit slot/session selector and rejects ambiguous plain reply
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'archived': False}}), \
             patch.object(t3_client, 'send_message', return_value={'exit_code': 0}):
            multi_cid = self.message('send_ab', 'A、B 先检查状态', quotes=[board_body])
            while board.process_pending(self.root):
                pass
        multi_receipt = self.receipt(multi_cid)
        self.assertIn(f'会话ID：{tid_a}', multi_receipt)
        self.assertIn(f'会话ID：{tid_b}', multi_receipt)

        with patch.object(t3_client, 'send_message') as mock_send:
            amb_cid = self.message('amb_multi', '继续执行吧', quotes=[multi_receipt])
            mock_send.assert_not_called()
        self.assertIn('包含多个 Agent 会话', self.receipt(amb_cid))

        sent_b = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid_b, 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent_b.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r_b'})[1]):
            self.message('pick_b', 'B 再补充一份测试报告', quotes=[multi_receipt])
        self.assertEqual(len(sent_b), 1)
        self.assertEqual(sent_b[0][0], tid_b)
        self.assertIn('再补充一份测试报告', sent_b[0][1])
