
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

    def click(self, key, channel='private_bot', **values):
        card = self.sent[-1]
        ev = dict(sender=self.owner,chatid=self.owner,bot_channel=channel,task_id=card['task_id'],event_key=key,
                  selected_map={k:[v] for k,v in values.items()})
        return cards.consume(self.root, ev)

    def test_ask_race_and_text_supersedes(self):
        ask = agent_relay.register_ask(self.root,thread_id='agent-thread-123',body='问题',session_code='A-CAFE',chatid=self.owner,options=['是','否'])
        cards.offer_ask(self.root,'private_bot',self.owner,ask,['是','否'])
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(lambda _:self.click('B'),range(2))),[False,True])
        with business.db(self.root) as c:
            fwd = c.execute('SELECT * FROM agent_relay_forwards').fetchone()
            self.assertEqual((fwd['thread_id'], fwd['reply_text']),('agent-thread-123','主人选择：B（否）'))
        ask2 = agent_relay.register_ask(self.root,thread_id='agent-thread-234',body='问题2',session_code='A-BEEF',chatid=self.owner,options=['继续'])
        cards.offer_ask(self.root,'private_bot',self.owner,ask2,['继续'])
        with business.db(self.root,True) as c:
            self.assertTrue(agent_relay.intake_reply(c,self.root,_make_item(self.owner,'reply','A-BEEF 继续'),time.time()))
        self.assertFalse(self.click('A'))

    def test_invalid_task_and_expired_card(self):
        with business.db(self.root,True) as c:
            with self.assertRaises(ValueError):
                cards.register(c,'focus_new','private_bot',self.owner,'x',{'task_id':'bad:task'})
            wire=cards.register(c,'bridge_update','private_bot',self.owner,'v',cards.buttons('升级',[('later','稍后')]))
            c.execute('UPDATE interactive_cards SET expires_at=1')
        self.sent.append(wire)
        self.assertFalse(self.click('later'))

    def test_clarify_multiple_and_text_supersede(self):
        questions=[{'question':'画面','options':['远','近']},{'question':'速度','options':['快','慢']}]
        with business.db(self.root,True) as c:
            clarifications.open_question(c,self.cid,thread_id=None,chat=self.owner,sender=self.owner,origin='pregate',
                                        reason='选择',questions=questions,bot_channel='private_bot')
            qid=c.execute('SELECT qid FROM clarifications').fetchone()[0]
        cards.after_receipt(self.root,self.case,'clarify:'+qid,'正文','private_bot',self.owner)
        self.assertTrue(self.click('submit',q0='1',q1='0'))
        self.assertFalse(self.click('submit',q0='1',q1='0'))
        with business.db(self.root) as c:
            self.assertEqual(c.execute('SELECT answer_text FROM clarifications').fetchone()[0],'近\n快')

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

