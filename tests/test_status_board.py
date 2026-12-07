"""Owner DM intake -> frozen letter -> durable command -> receipt (all transports mocked)."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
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

    def receipt(self, cid, phase='first'):
        with business.db(self.root) as c:
            row = c.execute('SELECT body FROM chat_receipts WHERE case_id=? AND phase=?', (cid, phase)).fetchone()
            return row[0] if row else None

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
                                  ('停掉 A','A','cancel'),('A 进度','A','detail'),('A、B 归档','AB','archive'),
                                  ('A 出检查点','A','checkpoint'),('整理检查点 A','A','checkpoint'),
                                  ('给 A 发：出检查点','A','checkpoint'),('A、B 出检查点','AB','checkpoint')]:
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

    def test_board_checkpoint_and_cold_relay_new_task(self):
        self.create_projection()
        tid_c = 'mcp:cccccccc-cccc-cccc-cccc-cccccccccccc'
        with closing(sqlite3.connect(self.home / 'userdata/statev2.sqlite')) as c:
            c.execute(
                'INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)',
                (tid_c, '冷风险音频任务', 'p', business.utc(time.time() + 100),
                 json.dumps({'modelSelection': {'model': 'fixture'}}), None, None),
            )
            c.execute(
                'INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,NULL)',
                (tid_c, 1, tid_c + ':run', 'failed', '{}'),
            )
            c.commit()
        queued_cid = self.message('queued_no_tid', '尚无线程的排队任务')
        board_id = self.message('board_ckpt', '【看状态】')
        board.process_pending(self.root)
        board_body = self.receipt(board_id)
        self.assertIn('A 出检查点', board_body)
        self.assertIn('A、B 新开', board_body)
        with business.db(self.root) as c:
            slot_map = {r['thread_id'] or r['case_id']: r['slot']
                        for r in c.execute('SELECT slot, thread_id, case_id FROM status_board_items')}
        slot_c = slot_map[tid_c]
        slot_q = slot_map[queued_cid]

        # 1. "<slot> 出检查点" injects standardized checkpoint-template.md instruction
        sent_cmds = []
        with patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid_c, 'archived': False}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent_cmds.append((t, m)), {'exit_code': 0})[1]):
            ckpt_cid = self.message('ckpt_c', f'{slot_c} 出检查点', quotes=[board_body])
            board.process_pending(self.root)
        self.assertEqual(len(sent_cmds), 1)
        self.assertEqual(sent_cmds[0][0], tid_c)
        self.assertEqual(sent_cmds[0][1], agent_relay.CHECKPOINT_INSTRUCTION)
        self.assertIn(f'已下发出检查点指令 [{slot_c}] · 会话ID：{tid_c}', self.receipt(ckpt_cid))

        # 2. Failed source thread on "新开：<slot> 从检查点接力" falls back to cold distillation without waking tid_c
        started = []
        archived = []
        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': tid_c, 'projectId': 'p', 'status': 'failed', 'archived': False}}), \
             patch.object(t3_client, 'send_message') as mock_send, \
             patch.object(t3_client, 'archive_thread', side_effect=lambda r, t: (archived.append(t), {'ok': True})[1]), \
             patch.object(t3_client, 'start_thread', side_effect=lambda r, pid, prov, mdl, title, prompt, **kw: (started.append((pid, prov, mdl, title, prompt, kw)), {'exit_code': 0, 'thread_id': 'mcp:new-cold-c'})[1]):
            relay_cid = self.message('relay_c', f'新开：{slot_c} 从检查点接力，继续排查音频问题', quotes=[board_body])
            while board.process_pending(self.root):
                pass
            mock_send.assert_not_called()
        self.assertEqual(archived, [tid_c])
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0], 'p')
        self.assertIn(f'（{tid_c}）', started[0][4])
        self.assertIn('research 子代理', started[0][4])
        self.assertIn('继续排查音频问题', started[0][4])
        self.assertIn('已受理新开接力', self.receipt(relay_cid, 'first'))
        final_rec = self.receipt(relay_cid, 'final')
        self.assertIn('降级冷蒸馏', final_rec)
        self.assertIn('会话ID：mcp:new-cold-c', final_rec)

        # 3. Invalid slot or missing threadId returns clean control receipt without spawning work case
        bad_slot_cid = self.message('relay_z', '新开：Z 从检查点接力', quotes=[board_body])
        self.assertIn('有效字母', self.receipt(bad_slot_cid))
        no_tid_cid = self.message('relay_q', f'新开：{slot_q} 从检查点接力', quotes=[board_body])
        self.assertIn('尚无关联的 T3 线程', self.receipt(no_tid_cid))

        # 4. Unrelated "新开：..." / English "新开：I want..." / "【新任务】..." quoting the board are NOT hijacked
        for mid, txt in [
            ('plain_new', '新开：帮我写个汇总脚本'),
            ('plain_en', '新开：I want to build a tool'),
            ('plain_task', '【新任务】A 方案和 B 方案对比一下'),
        ]:
            cid_plain = self.message(mid, txt, quotes=[board_body])
            with business.db(self.root) as c:
                row = c.execute('SELECT mode, category FROM cases WHERE id=?', (cid_plain,)).fetchone()
                self.assertEqual((row['mode'], row['category']), ('t3', 'work'), msg=txt)

    def test_nospace_and_mixed_batch_parse_controls(self):
        # No-space & leading 让
        for text, want in [
            ('A、G、H、I出检查点', [(['A', 'G', 'H', 'I'], 'checkpoint', '')]),
            ('让A出检查点', [(['A'], 'checkpoint', '')]),
            ('B新开', [(['B'], 'relay', '')]),
            ('C取消', [(['C'], 'cancel', '')]),
            ('给A发：出检查点', [(['A'], 'checkpoint', '')]),
            ('给A发：继续', [(['A'], 'send', '继续')]),
            ('A 出检查点；B 新开；C 取消', [(['A'], 'checkpoint', ''), (['B'], 'relay', ''), (['C'], 'cancel', '')]),
            ('A: 继续做 | B 归档', [(['A'], 'send', '继续做'), (['B'], 'archive', '')]),
            ('A 出检查点\nG 出检查点\nH 出检查点\nI 出检查点', [
                (['A'], 'checkpoint', ''), (['G'], 'checkpoint', ''),
                (['H'], 'checkpoint', ''), (['I'], 'checkpoint', ''),
            ]),
            ('A 出检查点\nB 新开：继续排查\nC 取消', [
                (['A'], 'checkpoint', ''), (['B'], 'relay', '继续排查'), (['C'], 'cancel', ''),
            ]),
            ('让A出检查点、B新开、C取消', [
                (['A'], 'checkpoint', ''), (['B'], 'relay', ''), (['C'], 'cancel', ''),
            ]),
            ('A 请帮我：\n1. 修日志\n2. 跑单测\n---\nB 归档', [
                (['A'], 'send', '请帮我：\n1. 修日志\n2. 跑单测'), (['B'], 'archive', ''),
            ]),
            # Safeguards: must NOT split ordinary prose/lists
            ('A 请改一下：把超时改成30；顺便加日志', [(['A'], 'send', '请改一下：把超时改成30；顺便加日志')]),
            ('A 请按如下修改：\n1. 检查日志\n2. 运行测试', [(['A'], 'send', '请按如下修改：\n1. 检查日志\n2. 运行测试')]),
            ('A I agree, B is wrong', [(['A'], 'send', 'I agree, B is wrong')]),
            ('A：请看下面，B 也很重要', [(['A'], 'send', '请看下面，B 也很重要')]),
            ('A、B 先别提交', [(['A', 'B'], 'send', '先别提交')]),
            ('新开：A 从检查点接力，继续排查音频问题', [(['A'], 'relay', '继续排查音频问题')]),
            ('A、B、E新开', [(['A', 'B', 'E'], 'relay', '')]),
            ('A, B, E 新开：继续推进', [(['A', 'B', 'E'], 'relay', '继续推进')]),
            ('A新开【模型：gpt-6.2-astra max】', [(['A'], 'relay', '【模型：gpt-6.2-astra max】')]),
            ('A 从检查点新开', [(['A'], 'relay', '')]),
            ('新开：A、B、E', [(['A', 'B', 'E'], 'relay', '')]),
            ('【新开】A、B', [(['A', 'B'], 'relay', '')]),
            ('新开：I want to build a tool', []),
            ('新开：帮我写个汇总脚本', []),
            ('【新任务】A 方案和 B 方案对比', []),
        ]:
            with self.subTest(text=text):
                self.assertEqual(board.parse_controls(text), want)

    def test_mixed_batch_execution_and_duplicate_slot_guard(self):
        self.create_projection()
        board_id = self.message('board_mix', '【看状态】')
        board.process_pending(self.root)
        board_body = self.receipt(board_id)
        with business.db(self.root) as c:
            slots = {r['slot']: r['thread_id'] for r in c.execute('SELECT slot, thread_id FROM status_board_items')}
        tid_a, tid_b, tid_c = slots['A'], slots['B'], slots['C']

        # Duplicate slot in one batch is rejected cleanly without side effects
        with patch.object(t3_client, 'send_message') as mock_send, \
             patch.object(t3_client, 'archive_thread') as mock_arch:
            dup_cid = self.message('dup_a', 'A 出检查点；A 归档', quotes=[board_body])
            self.assertFalse(board.process_pending(self.root))
            mock_send.assert_not_called()
            mock_arch.assert_not_called()
        self.assertIn('重复下达', self.receipt(dup_cid))

        # Mixed batch: A checkpoint, B relay new state machine, C cancel
        sent = []
        rpc_calls = []
        started = []
        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'show_thread', side_effect=lambda r, t, **kw: {
                 'thread': {
                     'threadId': t, 'projectId': 'f', 'archived': False,
                     'status': 'failed' if t == tid_b else 'idle',
                 }
             }), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (sent.append((t, m)), {'exit_code': 0})[1]), \
             patch.object(t3_client, 'archive_thread', return_value={'ok': True}), \
             patch.object(t3_client, 'start_thread', side_effect=lambda r, pid, prov, mdl, title, prompt, **kw: (started.append((pid, prompt)), {'exit_code': 0, 'thread_id': 'mcp:new-mix-b'})[1]), \
             patch.object(t3_client, 'inspect_thread_runtime', return_value={'run_id': 'run_c', 'run_status': 'running'}), \
             patch.object(t3_client, '_ws_rpc_call', side_effect=lambda r, m, p: (rpc_calls.append((m, p)), {'_tag': 'Success'})[1]):
            mix_cid = self.message('mix_1', '让A出检查点、B新开、C取消', quotes=[board_body])
            while board.process_pending(self.root):
                pass
        receipt = self.receipt(mix_cid, 'first')
        self.assertIn(f'[A] 已下发出检查点指令 [A] · 会话ID：{tid_a}', receipt)
        self.assertIn('[B] 已受理新开接力', receipt)
        self.assertIn('[C] 已请求中断', receipt)
        self.assertEqual(sent, [(tid_a, agent_relay.CHECKPOINT_INSTRUCTION)])
        self.assertEqual(len(rpc_calls), 1)
        self.assertEqual((rpc_calls[0][1]['threadId'], rpc_calls[0][1]['runId']), (tid_c, 'run_c'))
        self.assertEqual(len(started), 1)
        self.assertIn(f'（{tid_b}）', started[0][1])
        final_mix = self.receipt(mix_cid, 'final')
        self.assertIn('[B]', final_mix)
        self.assertIn('会话ID：mcp:new-mix-b', final_mix)

        # Mixed batch starting with "新开：A 从检查点接力；B 归档" works end-to-end cleanly
        started2 = []
        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'show_thread', side_effect=lambda r, t, **kw: {
                 'thread': {'threadId': t, 'projectId': 'p', 'archived': False, 'status': 'failed' if t == tid_a else 'idle'}
             }), \
             patch.object(t3_client, 'archive_thread', return_value={'ok': True}) as mock_arch, \
             patch.object(t3_client, 'start_thread', side_effect=lambda r, pid, prov, mdl, title, prompt, **kw: (started2.append((pid, prompt)), {'exit_code': 0, 'thread_id': 'mcp:new-mix-a'})[1]):
            mix2_cid = self.message('mix_2', '新开：A 从检查点接力；B 归档', quotes=[board_body])
            while board.process_pending(self.root):
                pass
        receipt2 = self.receipt(mix2_cid, 'first')
        self.assertIn('[A] 已受理新开接力', receipt2)
        self.assertIn('[B] 已归档', receipt2)
        self.assertEqual([c.args[1] for c in mock_arch.call_args_list], [tid_b, tid_a])
        self.assertEqual(len(started2), 1)
        self.assertIn('会话ID：mcp:new-mix-a', self.receipt(mix2_cid, 'final'))

    def test_parse_checkpoint_reply_variants(self):
        path1, prompt1 = board.parse_checkpoint_reply(
            '已落盘：[checkpoint.md](file:///C:/Example/Workspace/checkpoint.md)\n\n'
            '### 开局提示词\n```text\n请先读 C:/Example/Workspace/checkpoint.md 并继续调优跳跃弧线。\n```'
        )
        self.assertEqual(path1, 'C:/Example/Workspace/checkpoint.md')
        self.assertIn('继续调优跳跃弧线', prompt1)

        path2, prompt2 = board.parse_checkpoint_reply(
            '检查点写入 `C:\\Work\\proj\\checkpoint.md`。\n\n'
            '**可直接复制喂给新线程的开局提示词：**\n'
            '> 读取 checkpoint.md\n> 继续执行第 3 步验证'
        )
        self.assertEqual(path2, 'C:\\Work\\proj\\checkpoint.md')
        self.assertEqual(prompt2, '读取 checkpoint.md\n继续执行第 3 步验证')

        path3, prompt3 = board.parse_checkpoint_reply(
            '已生成 `scratch/checkpoint-v2.md`。\n\n```markdown\n接力继续：先核对 P4 锁再提交。\n```'
        )
        self.assertEqual(path3, 'scratch/checkpoint-v2.md')
        self.assertIn('核对 P4 锁', prompt3)

        path4, prompt4 = board.parse_checkpoint_reply(
            '已落盘 `D:\\Work\\checkpoint.md`。\n开局提示词：请读取 D:\\Work\\checkpoint.md，直接继续验证。'
        )
        self.assertEqual(path4, 'D:\\Work\\checkpoint.md')
        self.assertEqual(prompt4, '请读取 D:\\Work\\checkpoint.md，直接继续验证。')

    def test_multi_slot_hot_running_and_cold_relay_state_machine(self):
        # Full projection with workspace_root, worktreePath, branch, runtimeMode, interactionMode, modelSelection
        path = self.home / 'userdata/statev2.sqlite'
        path.parent.mkdir(parents=True, exist_ok=True)
        wt_dir = self.root / 'wt-a'
        wt_dir.mkdir(exist_ok=True)
        now = time.time()
        tid_a = 'mcp:aaaa1111-1111-1111-1111-111111111111'  # healthy idle in dev project with worktree
        tid_b = 'mcp:bbbb2222-2222-2222-2222-222222222222'  # running -> finishes -> checkpoint -> archive busy retry -> launch
        tid_c = 'mcp:cccc3333-3333-3333-3333-333333333333'  # unrelated slot for non-blocking check
        tid_e = 'mcp:eeee5555-5555-5555-5555-555555555555'  # archived -> auto cold fallback without waking
        with closing(sqlite3.connect(path)) as c:
            c.executescript("""
              CREATE TABLE projection_projects(project_id,title,workspace_root,archived_at,deleted_at);
              INSERT INTO projection_projects VALUES
                ('proj-dev','Development','C:/Example/Workspace',NULL,NULL),
                ('proj-feiyu','肥鱼任务','C:/WecomTasks',NULL,NULL);
              CREATE TABLE orchestration_v2_projection_threads(thread_id,title,project_id,updated_at,payload_json,archived_at,deleted_at);
              CREATE TABLE orchestration_v2_projection_runs(thread_id,ordinal,run_id,status,provider_instance_id,payload_json,completed_at);
              CREATE TABLE orchestration_v2_projection_runtime_requests(thread_id,status);
            """)
            entries = [
                (tid_a, '跳跃手感调优', 'proj-dev', now - 10, {
                    'runtimeMode': 'full-access', 'interactionMode': 'default',
                    'worktreePath': str(wt_dir), 'branch': 'feat/jump',
                    'modelSelection': {'instanceId': 'antigravity', 'model': 'gemini-4-neon', 'options': [{'id': 'thought_level', 'value': 'high'}]},
                }, 'completed', 'antigravity', 'r_a1'),
                (tid_b, '动作批处理', 'proj-dev', now - 20, {
                    'runtimeMode': 'full-access', 'interactionMode': 'default',
                    'worktreePath': None, 'branch': None,
                    'modelSelection': {'instanceId': 'codex', 'model': 'gpt-6.2-astra', 'options': [{'id': 'reasoningEffort', 'value': 'high'}]},
                }, 'running', 'codex', 'r_b1'),
                (tid_c, '其他任务', 'proj-feiyu', now - 30, {
                    'runtimeMode': 'full-access', 'interactionMode': 'default',
                    'modelSelection': {'instanceId': 'antigravity', 'model': 'gemini-4-hydrogen', 'options': [{'id': 'thought_level', 'value': 'high'}]},
                }, 'completed', 'antigravity', 'r_c1'),
                (tid_e, '旧归档研究', 'proj-dev', now - 40, {
                    'runtimeMode': 'full-access', 'interactionMode': 'default',
                    'modelSelection': {'instanceId': 'antigravity', 'model': 'gemini-4-neon', 'options': [{'id': 'thought_level', 'value': 'high'}]},
                }, 'completed', 'antigravity', 'r_e1'),
            ]
            for tid, title, pid, ts, meta, st, prov, rid in entries:
                c.execute('INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)',
                          (tid, title, pid, business.utc(ts), json.dumps(meta), None, None))
                c.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,NULL)',
                          (tid, 1, rid, st, prov, json.dumps({'modelSelection': meta['modelSelection']})))
            c.commit()

        board_cid = self.message('b_multi', '【看状态】')
        board.process_pending(self.root)
        board_body = self.receipt(board_cid)
        with business.db(self.root) as c:
            slot_by_tid = {r['thread_id']: r['slot'] for r in c.execute('SELECT slot, thread_id FROM status_board_items')}
        sa, sb, sc, se = slot_by_tid[tid_a], slot_by_tid[tid_b], slot_by_tid[tid_c], slot_by_tid[tid_e]

        # Dynamic mock state for A, B, E
        thread_state = {
            tid_a: {'threadId': tid_a, 'projectId': 'proj-dev', 'status': 'completed', 'latestRunId': 'r_a1', 'runCount': 1, 'updatedAt': 't1', 'archived': False},
            tid_b: {'threadId': tid_b, 'projectId': 'proj-dev', 'status': 'running', 'activeRunId': 'r_b1', 'latestRunId': 'r_b1', 'runCount': 1, 'updatedAt': 't1', 'archived': False},
            tid_c: {'threadId': tid_c, 'projectId': 'proj-feiyu', 'status': 'completed', 'latestRunId': 'r_c1', 'runCount': 1, 'updatedAt': 't1', 'archived': False},
            tid_e: {'threadId': tid_e, 'projectId': 'proj-dev', 'status': 'completed', 'latestRunId': 'r_e1', 'runCount': 1, 'updatedAt': 't1', 'archived': True},
        }
        messages_by_tid = {tid_a: [], tid_b: [], tid_e: []}
        sent_messages = []
        archive_calls = []
        b_archive_attempts = [0]
        launched = []

        def fake_show(root, tid, messages=6, timeout=15):
            return {'thread': dict(thread_state[tid]), 'messages': list(messages_by_tid.get(tid, []))}

        def fake_send(root, tid, msg, wait=False, timeout=30):
            sent_messages.append((tid, msg))
            run_id = f'{tid}:ckpt'
            thread_state[tid].update(status='running', activeRunId=run_id, latestRunId=run_id,
                                     runCount=thread_state[tid]['runCount'] + 1, updatedAt='t_ckpt_run')
            return {'exit_code': 0, 'thread_id': tid, 'run_id': run_id}

        def fake_archive(root, tid):
            archive_calls.append(tid)
            if tid == tid_b and b_archive_attempts[0] == 0:
                b_archive_attempts[0] += 1
                return {'ok': False, 'busy': True, 'error': 'active_cleanup'}
            thread_state[tid]['archived'] = True
            return {'ok': True, 'already_archived': False, 'busy': False}

        def fake_launch(root, project_id, source, target, title, prompt, *, thread_id):
            launched.append(dict(project_id=project_id, source=source, target=target, title=title, prompt=prompt, thread_id=thread_id))
            return {'exit_code': 0, 'thread_id': thread_id, 'run_id': 'r_new', 'raw': {}}

        live_cat = {
            'providers': {'antigravity': {'enabled': True}, 'codex': {'enabled': True}},
            'models': [
                {'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high', 'xhigh'], 'default': 'high', 'service_tiers': []},
                {'provider': 'codex', 'id': 'gpt-6.2-astra', 'option_id': 'reasoningEffort', 'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'low', 'service_tiers': ['default', 'priority']},
            ],
        }

        t0 = time.time() + 1.0
        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'live_catalog', return_value=live_cat), \
             patch.object(t3_client, 'show_thread', side_effect=fake_show), \
             patch.object(t3_client, 'send_message', side_effect=fake_send), \
             patch.object(t3_client, 'archive_thread', side_effect=fake_archive), \
             patch.object(t3_client, 'launch_in_source_workspace', side_effect=fake_launch):

            # Owner sends "<sa>、<sb>、<se>新开"
            relay_cid = self.message('multi_new', f'{sa}、{sb}、{se}新开', quotes=[board_body])
            # Enqueue all 3 command slots -> immediate first receipt
            for _ in range(3):
                self.assertTrue(board.process_pending(self.root, include_relays=False))
            first_rec = self.receipt(relay_cid, 'first')
            self.assertIn(f'[{sa}] 已受理新开接力', first_rec)
            self.assertIn(f'[{sb}] 已受理新开接力', first_rec)
            self.assertIn(f'[{se}] 已受理新开接力', first_rec)
            self.assertIsNone(self.receipt(relay_cid, 'final'))

            # Duplicate click guard while in progress
            dup_relay = self.message('dup_click', f'{sa}新开', quotes=[board_body])
            self.assertTrue(board.process_pending(self.root, include_relays=False))
            self.assertIn('已有一条进行中的新开接力', self.receipt(dup_relay, 'first'))

            # Step 1 (t0): init -> A goes send_checkpoint, B goes wait_idle (NOT interrupted!), E goes cold launch_new
            self.assertTrue(board.process_relays(self.root, now=t0))
            # Step 2 (t0): A sends checkpoint, E launches cold relay immediately!
            self.assertTrue(board.process_relays(self.root, now=t0))
            self.assertEqual([t for t, _ in sent_messages], [tid_a])
            self.assertEqual(sent_messages[0][1], agent_relay.CHECKPOINT_INSTRUCTION)
            self.assertEqual(len(launched), 1)  # E already launched via cold fallback without waking tid_e!
            self.assertIn(f'（{tid_e}）', launched[0]['prompt'])
            self.assertIn('research 子代理', launched[0]['prompt'])
            self.assertEqual(launched[0]['project_id'], 'proj-dev')
            self.assertEqual(launched[0]['target']['model'], 'gemini-4-neon')

            # While A & B are waiting, an unrelated board action (archive C) executes immediately without blocking!
            c_arch_cid = self.message('arch_c_mid', f'{sc} 归档', quotes=[board_body])
            self.assertTrue(board.process_pending(self.root, include_relays=False))
            self.assertIn('已归档', self.receipt(c_arch_cid, 'first'))
            self.assertIn(tid_c, archive_calls)

            # A finishes checkpoint turn; B finishes its original running turn naturally
            thread_state[tid_a].update(status='completed', activeRunId=None, updatedAt='t_a_done')
            messages_by_tid[tid_a] = [{
                'role': 'assistant', 'runId': f'{tid_a}:ckpt',
                'text': '已落盘 `C:/Example/Workspace/checkpoint.md`。\n\n### 开局提示词\n```text\n请先读 C:/Example/Workspace/checkpoint.md，继续调跳跃滞空曲线。\n```',
            }]
            thread_state[tid_b].update(status='completed', activeRunId=None, updatedAt='t_b_idle')

            # First stable observation at t0 + 5
            self.assertTrue(board.process_relays(self.root, now=t0 + 5))
            # Second observation at t0 + 9 (>= 3s settle) -> A parses & moves to archive_source; B moves to send_checkpoint
            self.assertTrue(board.process_relays(self.root, now=t0 + 9))
            # Next step at t0 + 9 -> A archives & moves to launch_new; B sends CHECKPOINT_INSTRUCTION
            self.assertTrue(board.process_relays(self.root, now=t0 + 9))
            self.assertEqual([t for t, _ in sent_messages], [tid_a, tid_b])
            self.assertIn(tid_a, archive_calls)
            # A launches new thread inheriting proj-dev, worktreePath, branch, runtimeMode, model, checkpoint path & handoff prompt
            self.assertTrue(board.process_relays(self.root, now=t0 + 9))
            self.assertEqual(len(launched), 2)
            launch_a = launched[1]
            self.assertEqual(launch_a['project_id'], 'proj-dev')
            self.assertEqual(launch_a['source']['worktreePath'], str(wt_dir))
            self.assertEqual(launch_a['source']['branch'], 'feat/jump')
            self.assertEqual(launch_a['target']['model'], 'gemini-4-neon')
            self.assertIn('C:/Example/Workspace/checkpoint.md', launch_a['prompt'])
            self.assertIn('继续调跳跃滞空曲线', launch_a['prompt'])

            # Now B completes its checkpoint turn
            thread_state[tid_b].update(status='completed', activeRunId=None, updatedAt='t_b_ckpt_done')
            messages_by_tid[tid_b] = [{
                'role': 'assistant', 'runId': f'{tid_b}:ckpt',
                'text': '已落盘 `C:/Example/Workspace/batch-checkpoint.md`。\n开局提示词：读取 batch-checkpoint.md 并跑完余下 12 条动画校验。',
            }]
            self.assertTrue(board.process_relays(self.root, now=t0 + 13))
            self.assertTrue(board.process_relays(self.root, now=t0 + 17))
            # B archive attempt 1 returns busy -> schedules retry
            self.assertTrue(board.process_relays(self.root, now=t0 + 17))
            self.assertEqual(b_archive_attempts[0], 1)
            self.assertIsNone(self.receipt(relay_cid, 'final'))
            # B archive attempt 2 succeeds at t0 + 21 -> moves to launch_new
            self.assertTrue(board.process_relays(self.root, now=t0 + 21))
            # B launches inheriting codex / gpt-6.2-astra (high) -> all 3 done -> final summary receipt queued!
            self.assertTrue(board.process_relays(self.root, now=t0 + 21))
            self.assertEqual(len(launched), 3)
            launch_b = launched[2]
            self.assertEqual(launch_b['target']['provider'], 'codex')
            self.assertEqual(launch_b['target']['model'], 'gpt-6.2-astra')
            self.assertEqual(launch_b['target']['options'], {'reasoningEffort': 'high'})
            self.assertIn('C:/Example/Workspace/batch-checkpoint.md', launch_b['prompt'])
            self.assertIn('跑完余下 12 条动画校验', launch_b['prompt'])

        final_rec = self.receipt(relay_cid, 'final')
        self.assertIsNotNone(final_rec)
        self.assertIn(f'[{sa}] 已出检查点并归档（checkpoint.md）', final_rec)
        self.assertIn(f'会话ID：{launch_a["thread_id"]}', final_rec)
        self.assertIn(f'[{sb}] 已出检查点并归档（batch-checkpoint.md）', final_rec)
        self.assertIn(f'会话ID：{launch_b["thread_id"]}', final_rec)
        self.assertIn(f'[{se}] 原线程已归档，已降级冷蒸馏', final_rec)
        self.assertIn(f'会话ID：{launched[0]["thread_id"]}', final_rec)

        # Owner quoting the final summary receipt with "<sb> 再跑一遍验收" routes directly to B's NEW thread!
        routed = []
        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': launch_b['thread_id'], 'archived': False, 'status': 'idle'}}), \
             patch.object(t3_client, 'send_message', side_effect=lambda r, t, m, **kw: (routed.append((t, m)), {'exit_code': 0, 'thread_id': t, 'run_id': 'r_next'})[1]):
            self.message('follow_new_b', f'{sb} 再跑一遍验收', quotes=[final_rec])
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0][0], launch_b['thread_id'])
        self.assertIn('再跑一遍验收', routed[0][1])

    def test_relay_model_override_worktree_fallback_and_crash_recovery(self):
        self.create_projection()
        board_cid = self.message('b_ov', '【看状态】')
        board.process_pending(self.root)
        board_body = self.receipt(board_cid)
        with business.db(self.root) as c:
            slot_a_tid = c.execute("SELECT thread_id FROM status_board_items WHERE slot='A'").fetchone()[0]

        live_cat = {
            'providers': {'antigravity': {'enabled': True}, 'codex': {'enabled': True}},
            'models': [
                {'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high', 'xhigh'], 'default': 'high', 'service_tiers': []},
                {'provider': 'codex', 'id': 'gpt-6.2-astra', 'option_id': 'reasoningEffort', 'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'low', 'service_tiers': ['default', 'priority']},
            ],
        }

        # 1. Invalid explicit model rejected at intake with zero side effects
        with patch.object(t3_client, 'live_catalog', return_value=live_cat):
            bad_m = self.message('bad_model', 'A新开 【模型：gpt-9.9-fake max】', quotes=[board_body])
            self.assertIn('未在当前可用 T3 目录', self.receipt(bad_m, 'first'))
            with business.db(self.root) as c:
                self.assertEqual(c.execute('SELECT COUNT(*) FROM status_board_relays').fetchone()[0], 0)

        # 2. Explicit model override + worktree/branch drift graceful fallback to project root
        attempts = []

        def launch_drift(root, project_id, source, target, title, prompt, *, thread_id):
            attempts.append((source.get('worktreePath'), source.get('branch'), target, prompt))
            if source.get('branch') == 'old-branch':
                raise RuntimeError('source_branch_changed')
            return {'exit_code': 0, 'thread_id': thread_id, 'run_id': 'r_ok', 'raw': {}}

        with patch.object(t3_client, 'server_status', return_value={'ok': True}), \
             patch.object(t3_client, 'live_catalog', return_value=live_cat), \
             patch.object(t3_client, 'show_thread', return_value={
                 'thread': {
                     'threadId': slot_a_tid, 'projectId': 'p', 'status': 'failed', 'archived': False,
                     'runtimeMode': 'full-access', 'interactionMode': 'default',
                     'worktreePath': str(self.root), 'branch': 'old-branch',
                 }
             }), \
             patch.object(t3_client, 'archive_thread', return_value={'ok': True}), \
             patch.object(t3_client, 'launch_in_source_workspace', side_effect=launch_drift):
            ov_cid = self.message('ov_ok', 'A新开【模型：gpt-6.2-astra max】', quotes=[board_body])
            while board.process_pending(self.root):
                pass
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1][0], None)
        self.assertEqual(attempts[1][1], None)
        self.assertEqual(attempts[1][2]['provider'], 'codex')
        self.assertEqual(attempts[1][2]['model'], 'gpt-6.2-astra')
        self.assertEqual(attempts[1][2]['options'], {'reasoningEffort': 'max'})
        self.assertNotIn('【模型：', attempts[1][3])
        self.assertIn('原 worktree/分支已变化', self.receipt(ov_cid, 'final'))

        # 3. Crash recovery in sending_checkpoint & launching_new never replays side effects
        t_rec = 20000.0
        with business.db(self.root, True) as c:
            c.execute("DELETE FROM status_board_relays")
            c.execute(
                """INSERT INTO status_board_relays(
                       cid, slot, board_id, source_thread_id, source_title, stage, mode,
                       prev_run_id, prev_run_count, stage_started_at, next_check_at, updated_at
                   ) VALUES(?,?,?,?,?,'sending_checkpoint','hot','r1',1,?,?,?)""",
                (ov_cid, 'X', 'B-TEST', 'tid-crash-send', '崩溃恢复测试', t_rec - 60, t_rec - 10, t_rec - 60),
            )
            c.execute(
                """INSERT INTO status_board_relays(
                       cid, slot, board_id, source_thread_id, source_title, stage, mode,
                       new_thread_id, stage_started_at, next_check_at, updated_at
                   ) VALUES(?,?,?,?,?,'launching_new','hot','planned-uuid-1',?,?,?)""",
                (ov_cid, 'Y', 'B-TEST', 'tid-crash-launch', '崩溃恢复启动', t_rec - 60, t_rec - 10, t_rec - 60),
            )
        with patch.object(t3_client, 'show_thread', side_effect=lambda r, t, **kw: {
                 'thread': {'threadId': t, 'latestRunId': 'r2', 'runCount': 2, 'status': 'running', 'model': 'gemini-4-neon'}
             }), \
             patch.object(t3_client, 'send_message') as mock_send_never, \
             patch.object(t3_client, 'launch_in_source_workspace') as mock_launch_never:
            self.assertTrue(board.process_relays(self.root, now=t_rec))
            mock_send_never.assert_not_called()
            mock_launch_never.assert_not_called()
        with business.db(self.root) as c:
            sx = c.execute("SELECT stage, checkpoint_run_id FROM status_board_relays WHERE cid=? AND slot='X'", (ov_cid,)).fetchone()
            sy = c.execute("SELECT stage, new_thread_id, result FROM status_board_relays WHERE cid=? AND slot='Y'", (ov_cid,)).fetchone()
            self.assertEqual((sx['stage'], sx['checkpoint_run_id']), ('wait_checkpoint', 'r2'))
            self.assertEqual((sy['stage'], sy['new_thread_id']), ('done', 'planned-uuid-1'))
            self.assertIn('会话ID：planned-uuid-1', sy['result'])
