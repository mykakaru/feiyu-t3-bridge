
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
import json
from pathlib import Path
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import agent_relay
import business_queue as business
import case_streams
import chat_feedback
import clarifications
import focus_chat
import group_relay
import interactive_cards as cards
import private_bot_control
import status_board
from test_focus_chat import _setup_owner_root, _make_item


class CardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = _setup_owner_root(self.root)
        (self.root/'request-flow.json').write_text(json.dumps({'enabled_since_epoch':0.5}),encoding='utf8')
        self.sent = []
        def send(root, owner, card, **kwargs):
            self.sent.append(card)
            return {'success': True, 'errcode': 0}
        self.enterContext(patch.object(private_bot_control,'send_template_card',side_effect=send))
        self.enterContext(patch('bridge_control.send_owner_template_card',side_effect=lambda root,card,**kw:send(root,self.owner,card)))
        self.item = _make_item(self.owner,'case-fixture','主人请求')
        with business.db(self.root,True) as c:
            business.insert_source(c,self.item)
            self.cid = business.make_case(c,self.item,'t3',bot_channel='private_bot')
        self.case = dict(id=self.cid,chat=self.owner,body='',bot_channel='private_bot',category='work',mode='t3',expected=0,anchor=self.item['msgid'])

    def click(self, key, channel='private_bot', *, card=None, **values):
        card = card or self.sent[-1]
        ev = dict(sender=self.owner,chatid=self.owner,bot_channel=channel,task_id=card['task_id'],event_key=key,
                  selected_map={k:[v] for k,v in values.items()})
        return cards.consume(self.root, ev)

    def test_ask_race_and_text_supersedes(self):
        ask = agent_relay.register_ask(self.root,thread_id='agent-thread-123',body='问题',session_code='A-CAFE',chatid=self.owner,options=['是','否'])
        cards.offer_ask(self.root,'private_bot',self.owner,ask,['是','否'])
        self.assertEqual(self.sent[-1]['card_type'], 'vote_interaction')
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(lambda _:self.click('submit',choice='B'),range(2))),[False,True])
        with business.db(self.root) as c:
            fwd = c.execute('SELECT * FROM agent_relay_forwards').fetchone()
            self.assertEqual((fwd['thread_id'], fwd['reply_text']),('agent-thread-123','主人选择：B（否）'))
        ask2 = agent_relay.register_ask(self.root,thread_id='agent-thread-234',body='问题2',session_code='A-BEEF',chatid=self.owner,options=['继续'])
        cards.offer_ask(self.root,'private_bot',self.owner,ask2,['继续'])
        with business.db(self.root,True) as c:
            self.assertTrue(agent_relay.intake_reply(c,self.root,_make_item(self.owner,'reply','A-BEEF 继续'),time.time()))
        self.assertFalse(self.click('submit',choice='A'))

    def test_long_options_use_vertical_vote_card_and_custom_reply_flow(self):
        opts = [
            '选择保留原来的文件，并完整核对每段过渡和最后几帧。' * 5,
            '尺度OK，局部质感或图标再微调',
            '按我的具体意见重改',
        ]
        ask = agent_relay.register_ask(
            self.root, thread_id='agent-thread-hud', body='断点确认\n请确认 HUD 方向',
            session_code='A-CEAE', title='雾山 PC 2K+ 3A HUD', chatid=self.owner, options=opts,
        )
        cards.offer_ask(self.root, 'private_bot', self.owner, ask, opts)
        wire = self.sent[-1]
        self.assertEqual(wire['card_type'], 'vote_interaction')
        self.assertNotIn('button_list', wire)
        self.assertEqual(wire['checkbox']['mode'], 0)
        self.assertTrue(all(o['is_checked'] is False for o in wire['checkbox']['option_list']))
        self.assertIn('desc', wire['main_title'])
        texts = [o['text'] for o in wire['checkbox']['option_list']]
        self.assertEqual(texts[:3], [f'[A] {opts[0]}', f'[B] {opts[1]}', f'[C] {opts[2]}'])
        self.assertEqual(wire['checkbox']['option_list'][3]['id'], '__custom__')
        self.assertTrue(texts[3].startswith('✍️ 自定义回复'))

        # Selecting '✍️ 自定义回复' locks card & arms pending_custom_replies without waking Agent prematurely
        self.assertTrue(self.click('submit', choice='__custom__'))
        with business.db(self.root, True) as c:
            self.assertIsNone(c.execute('SELECT 1 FROM agent_relay_forwards').fetchone())
            pending = c.execute('SELECT * FROM pending_custom_replies').fetchone()
            self.assertEqual((pending['kind'], pending['target_ref'], pending['session_code']),
                             ('agent_ask', 'agent-thread-hud', 'A-CEAE'))
            # Even if Focus Chat is active on another thread, the armed custom reply wins once
            focus_chat._upsert_focus_session(c, self.owner, 'private_bot', 'other-focus-thread', '其他会话', 'p', None, time.time())
            # 【新任务】 explicitly bypasses custom reply without consuming the pending slot
            new_item = _make_item(self.owner, 'force-new-1', '【新任务】顺便查一下天气')
            new_row = {'chattype': 'single', 'chatid': self.owner, 'sender': self.owner, 'bot_channel': 'private_bot'}
            business.insert_source(c, new_item)
            business.ingest_new(c, self.root, new_row, new_item, time.time())
            self.assertIsNotNone(c.execute('SELECT 1 FROM pending_custom_replies').fetchone())

            # Next plain free-form message routes directly to A-CEAE and clears pending_custom_replies
            reply_item = _make_item(self.owner, 'custom-msg-1', '我希望把血条移到左下角，整体透明度调到75%')
            business.insert_source(c, reply_item)
            business.ingest_new(c, self.root, new_row, reply_item, time.time())
            self.assertIsNone(c.execute('SELECT 1 FROM pending_custom_replies').fetchone())
            fwd = c.execute("SELECT * FROM agent_relay_forwards WHERE mid='custom-msg-1'").fetchone()
            self.assertIsNotNone(fwd)
            self.assertEqual((fwd['thread_id'], fwd['match_kind'], fwd['reply_text']),
                             ('agent-thread-hud', 'card_custom', '我希望把血条移到左下角，整体透明度调到75%'))

    def test_skip_card_direct_quote_and_cancel_custom_reply(self):
        opts = ['方案A', '方案B']
        ask = agent_relay.register_ask(
            self.root, thread_id='agent-thread-quote', body='请确认方案\n—— 来自 Agent〔A-1234〕 · 标题 | threadId: agent-thread-quote',
            session_code='A-1234', title='标题', chatid=self.owner, options=opts,
        )
        cards.offer_ask(self.root, 'private_bot', self.owner, ask, opts)
        # Arm custom reply, then test '取消回复'
        self.assertTrue(self.click('submit', choice='__custom__'))
        row = {'chattype': 'single', 'chatid': self.owner, 'sender': self.owner, 'bot_channel': 'private_bot'}
        with business.db(self.root, True) as c:
            cancel_item = _make_item(self.owner, 'cancel-custom-1', '取消回复')
            business.insert_source(c, cancel_item)
            business.ingest_new(c, self.root, row, cancel_item, time.time())
            self.assertIsNone(c.execute('SELECT 1 FROM pending_custom_replies').fetchone())

        # Push a second ask card and skip the card completely by quoting the card header 'A-1234 · 标题'
        ask2 = agent_relay.register_ask(
            self.root, thread_id='agent-thread-quote', body='请确认方案2',
            session_code='A-1234', title='标题', chatid=self.owner, options=opts,
        )
        cards.offer_ask(self.root, 'private_bot', self.owner, ask2, opts)
        quoted_item = _make_item(self.owner, 'direct-quote-1', '不用选项，直接按极简暗色做')
        quoted_item['quotes'] = ['[卡片] A-1234 · 标题']
        with business.db(self.root, True) as c:
            business.insert_source(c, quoted_item)
            self.assertTrue(agent_relay.intake_reply(c, self.root, quoted_item, time.time()))
            fwd = c.execute("SELECT * FROM agent_relay_forwards WHERE mid='direct-quote-1'").fetchone()
            self.assertEqual((fwd['thread_id'], fwd['reply_text']), ('agent-thread-quote', '不用选项，直接按极简暗色做'))
            st = c.execute('SELECT state FROM interactive_cards WHERE task_id=?', (self.sent[-1]['task_id'],)).fetchone()[0]
            self.assertEqual(st, 'superseded')

    def test_single_clarify_card_custom_reply(self):
        questions = [{'question': '保留哪版落脚？', 'options': ['较早落脚', '较晚落脚']}]
        with business.db(self.root, True) as c:
            clarifications.open_question(c, self.cid, thread_id=None, chat=self.owner, sender=self.owner,
                                         origin='pregate', reason='选择', questions=questions, bot_channel='private_bot')
            qid = c.execute('SELECT qid FROM clarifications').fetchone()[0]
        cards.after_receipt(self.root, self.case, 'clarify:' + qid, '正文', 'private_bot', self.owner)
        self.assertEqual(self.sent[-1]['card_type'], 'vote_interaction')
        self.assertEqual(self.sent[-1]['checkbox']['option_list'][-1]['id'], '__custom__')
        self.assertTrue(self.click('submit', q0='__custom__'))
        row = {'chattype': 'single', 'chatid': self.owner, 'sender': self.owner, 'bot_channel': 'private_bot'}
        with business.db(self.root, True) as c:
            self.assertEqual(c.execute('SELECT state FROM clarifications WHERE qid=?', (qid,)).fetchone()[0], 'open')
            ans_item = _make_item(self.owner, 'clarify-custom-1', '两版都不要，落地帧提前 3 帧并加缓冲')
            business.insert_source(c, ans_item)
            business.ingest_new(c, self.root, row, ans_item, time.time())
            q_row = c.execute('SELECT state, answer_text FROM clarifications WHERE qid=?', (qid,)).fetchone()
            self.assertEqual((q_row['state'], q_row['answer_text']), ('answered', '两版都不要，落地帧提前 3 帧并加缓冲'))

    def test_invalid_task_and_expired_card(self):
        with business.db(self.root,True) as c:
            with self.assertRaises(ValueError):
                cards.register(c,'focus_new','private_bot',self.owner,'x',{'task_id':'bad:task'})
            wire=cards.register(c,'bridge_update','private_bot',self.owner,'v',cards.buttons('升级',[('later','稍后')]))
            c.execute('UPDATE interactive_cards SET expires_at=1')
        self.sent.append(wire)
        self.assertFalse(self.click('later'))

    def test_clarify_multiple_vote_cards_accept_out_of_order_once_all_are_answered(self):
        long_option = '继续沿用目前的镜头位置，检查人物从进入到离开画面的完整过程。' * 5
        questions = [
            {'question': '画面', 'options': ['拉远', long_option]},
            {'question': '速度', 'options': ['快', '慢']},
            {'question': '声音', 'options': ['保留', '关闭']},
        ]
        with business.db(self.root, True) as c:
            clarifications.open_question(c, self.cid, thread_id=None, chat=self.owner, sender=self.owner,
                                         origin='pregate', reason='选择', questions=questions, bot_channel='private_bot')
            qid = c.execute('SELECT qid FROM clarifications').fetchone()[0]
        cards.after_receipt(self.root, self.case, 'clarify:' + qid, '正文', 'private_bot', self.owner)
        self.assertEqual(len(self.sent), 3)
        for i, card in enumerate(self.sent):
            with self.subTest(question=i):
                self.assertEqual(card['card_type'], 'vote_interaction')
                self.assertNotIn('select_list', card)
                self.assertIn(f'{i + 1}/3', card['main_title']['title'])
                self.assertEqual(card['checkbox']['question_key'], f'q{i}')
                self.assertEqual(
                    [option['text'] for option in card['checkbox']['option_list']],
                    questions[i]['options'],
                )
        first, second, third = self.sent
        self.assertFalse(self.click('submit', channel='feiyu', card=third, q2='1'))
        self.assertTrue(self.click('submit', card=third, q2='1'))
        self.assertTrue(self.click('submit', card=first, q0='1'))
        self.assertFalse(self.click('submit', card=third, q2='1'))
        with business.db(self.root) as c:
            self.assertEqual(c.execute('SELECT state FROM clarifications').fetchone()[0], 'open')
            self.assertIsNone(c.execute("SELECT 1 FROM chat_receipts WHERE phase LIKE 'clarify_ack:%'").fetchone())
        self.assertTrue(self.click('submit', card=second, q1='0'))
        self.assertFalse(self.click('submit', card=second, q1='1'))
        with business.db(self.root) as c:
            question = c.execute('SELECT state, answer_text FROM clarifications').fetchone()
            self.assertEqual((question['state'], question['answer_text']), ('answered', f'{long_option}\n快\n关闭'))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM chat_receipts WHERE phase LIKE 'clarify_ack:%'").fetchone()[0], 1)

    def test_existing_clarify_dropdown_card_still_accepts_answer(self):
        questions = [{'question': '画面', 'options': ['远', '近']}, {'question': '速度', 'options': ['快', '慢']}]
        with business.db(self.root, True) as c:
            clarifications.open_question(c, self.cid, thread_id=None, chat=self.owner, sender=self.owner,
                                         origin='pregate', reason='选择', questions=questions, bot_channel='private_bot')
            qid = c.execute('SELECT qid FROM clarifications').fetchone()[0]
        legacy = cards.select(qid, [('q0', '画面', [('0', '远'), ('1', '近')]),
                                    ('q1', '速度', [('0', '快'), ('1', '慢')])])
        cards.offer(self.root, 'clarify', 'private_bot', self.owner, qid, legacy, {'questions': questions})
        self.assertTrue(self.click('submit', q0='1', q1='0'))
        self.assertFalse(self.click('submit', q0='1', q1='0'))
        with business.db(self.root) as c:
            self.assertEqual(c.execute('SELECT answer_text FROM clarifications').fetchone()[0], '近\n快')

    def test_draft_binds_body_before_send_and_cancel(self):
        for key in ('send','cancel'):
            with business.db(self.root,True) as c:
                case_id=business.make_case(c, dict(self.item,msgid='draft-'+key),'t3')
                d=group_relay.create_draft(c,case_id=case_id,bot_channel='private_bot',owner_chat=self.owner,
                    owner_sender=self.owner,target_chat_id='wrk_fixture_group',target_chat_name='测试群',body='测试正文'+key)
            cards.after_receipt(self.root,dict(self.case,id=case_id),'final',group_relay.format_draft_preview(d),'private_bot',self.owner)
            self.assertTrue(self.click(key))
            self.assertFalse(self.click(key))
            with business.db(self.root) as c:
                self.assertEqual(c.execute('SELECT state FROM group_drafts WHERE draft_id=?',(d['draft_id'],)).fetchone()[0],
                                 'approved_direct' if key=='send' else 'cancelled')
                self.assertEqual(bool(c.execute('SELECT 1 FROM chat_receipts WHERE phase=?',('group_relay:'+d['draft_id'],)).fetchone()),key=='send')

    def test_followup_draft_and_ignore(self):
        for key in ('draft','ignore'):
            fid='f_fixture_'+ ('ab1234' if key=='draft' else 'ab1235')
            with business.db(self.root,True) as c:
                c.execute("""INSERT INTO colleague_followups(id,chat,sender,source_mid,question,created_at,status)
                             VALUES(?,'wrk_fixture_group','peer',?,'如何操作？',?,'open')""",(fid,fid,time.time()))
            case=dict(self.case,body=json.dumps({'followup_id':fid}))
            cards.after_receipt(self.root,case,'colleague_push','正文','feiyu',self.owner)
            self.assertTrue(self.click(key,'feiyu'))
            self.assertFalse(self.click(key,'feiyu'))
            with business.db(self.root) as c:
                if key=='draft':
                    row=c.execute("SELECT * FROM cases WHERE anchor LIKE 'card_%' AND mode='t3'").fetchone()
                    self.assertIn('F-AB1234',row['title'])
                    self.assertEqual(c.execute('SELECT destination FROM request_routes WHERE case_id=?',(row['id'],)).fetchone()[0],'cross_group_draft')
                else:
                    self.assertEqual(c.execute('SELECT status FROM colleague_followups WHERE id=?',(fid,)).fetchone()[0],'ignored')

    def test_board_snapshot_commands_and_log(self):
        with business.db(self.root,True) as c:
            case=c.execute('SELECT * FROM cases WHERE id=?',(self.cid,)).fetchone()
            body=status_board.freeze(c,case,'测试',[{'thread_id':'thread_1','title':'测试','status':'running'}])
        cards.after_receipt(self.root,self.case,'first',body,'private_bot',self.owner)
        self.assertTrue(self.click('submit',slot='A',action='log_full'))
        self.assertFalse(self.click('submit',slot='A',action='archive'))
        with business.db(self.root) as c:
            cmd=c.execute('SELECT * FROM status_board_commands').fetchone()
            item=c.execute('SELECT * FROM status_board_items').fetchone()
        with patch.object(status_board,'projection',return_value=None),patch('t3_client.show_thread',return_value={
                'thread':{'threadId':'thread_1'},'messages':[{'role':'assistant','text':'内容'}]}) as show:
            self.assertIn('内容',status_board.operate(self.root,cmd,item))
            show.assert_called_once_with(self.root,'thread_1',messages=16)
            with patch('t3_client.inspect_thread_runtime',return_value={'run_id':'r'}),patch('engine_router.read_live_run_progress',return_value={'tool_count':4,'todo_steps':[dict(text='审核',status='completed')]}):
                result=status_board.operate(self.root,dict(cmd,action='detail'),item)
                self.assertIn('已执行 4 步',result)
                self.assertIn('✅ 审核',result)

    def test_focus_ttl_channel_and_failed_middle_chunk(self):
        with business.db(self.root,True) as c:
            for channel in ('feiyu','private_bot'):
                focus_chat._upsert_focus_session(c,self.owner,channel,'thread_'+channel,'t','p',None,100)
            self.assertFalse(focus_chat.intake_command(c,self.root,self.item,101,'feiyu'))
            self.assertFalse(focus_chat.intake_focused_message(c,self.root,{},self.item,2801,'private_bot'))
            rows=dict(c.execute('SELECT bot_channel,thread_id FROM focus_sessions'))
            self.assertEqual(rows,{'private_bot':None,'feiyu':'thread_feiyu'})
        with patch.object(focus_chat,'chunk_markdown',return_value=['a','b','c']),patch.object(private_bot_control,'send_markdown',
                side_effect=[{'errcode':0},{'errcode':12},{'errcode':0}]) as send:
            self.assertEqual(focus_chat.send_markdown_chunked(self.root,self.owner,'long')['errcode'],12)
            self.assertEqual(send.call_count,2)

    def test_stream_overlay_throttle_final_and_timeout(self):
        with patch.object(private_bot_control,'send_stream',return_value={'success':True,'errcode':0}) as send:
            self.assertTrue(case_streams.deliver(self.root,self.case,'first',self.owner,'收到',now=10))
            case_streams.refresh(self.root,now=12)
            self.assertEqual(send.call_count,1)
            case_streams.refresh(self.root,now=13)
            self.assertEqual(send.call_count,2)
            self.assertTrue(case_streams.deliver(self.root,self.case,'plan_handshake',self.owner,'思路同步',now=20))
            case_streams.refresh(self.root,now=550)
            self.assertTrue(send.call_args.kwargs['finish'])
            self.assertIsNone(case_streams.deliver(self.root,self.case,'final',self.owner,'另发',now=551))
            with business.db(self.root,True) as c:
                c.execute('DELETE FROM case_streams')
            case_streams.deliver(self.root,self.case,'first',self.owner,'收到',now=700)
            self.assertTrue(case_streams.deliver(self.root,self.case,'final',self.owner,'办完',now=702))
            self.assertEqual(send.call_args.args[-1],'办完')
            self.assertTrue(send.call_args.kwargs['finish'])

