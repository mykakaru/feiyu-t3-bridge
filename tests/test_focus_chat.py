"""Unit tests for focus_chat sticky active thread / continuous chat."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")

import sys as _sys
from pathlib import Path as _Path
_BRIDGE_DIR = str(_Path(__file__).resolve().parent.parent / 'bridge')
if _BRIDGE_DIR not in _sys.path:
    _sys.path.insert(0, _BRIDGE_DIR)

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import interactive_cards as cards
import agent_relay
import business_queue
import clarifications
import focus_chat
import private_bot_control
import t3_client


def _setup_owner_root(tmpdir: Path):
    owner = 'OwnerWecomId'
    (tmpdir / 'identity_mapping.json').write_text(
        json.dumps({
            'owner_ws_userids': [owner],
            'verified_at': '2026-12-01T00:00:00Z',
            'correlated_msgid': 'msg_corr_1',
            'owner_confirmation': 'confirmed',
            'verification': 'authenticated ChatGPT owner confirmed this exact private message',
        }),
        encoding='utf-8',
    )
    (tmpdir / 't3-bridge-config.json').write_text(
        json.dumps({
            'enabled': True,
            'engine': 't3',
            't3_project_id': 'proj-1',
            't3_project_title': 'ExampleProject',
            'escalation_model': {
                'provider': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
            },
        }),
        encoding='utf-8',
    )
    (tmpdir / 'queue').mkdir(exist_ok=True)
    (tmpdir / 'media-state').mkdir(exist_ok=True)
    business_queue.initialize(tmpdir)
    return owner


def _make_item(owner, msgid, text='', *, quotes=None, attachments=None, chattype='single', sender=None, bot_channel='private_bot'):
    return {
        'msgid': msgid,
        'chatid': owner,
        'sender': sender or owner,
        'received_at': '2026-12-06T05:10:00Z',
        'chattype': chattype,
        'msgtype': 'mixed' if (text and attachments) else ('text' if text else 'file'),
        'direct': text,
        'bot_channel': bot_channel,
        'quotes': quotes or [],
        'attachments': attachments or [],
    }


def _make_row(owner, msgid, text='', *, quotes=None, attachments=None, bot_channel='private_bot'):
    parts = []
    for q in (quotes or []):
        parts.append({'type': 'text', 'quoted': True, 'text': q})
    if text:
        parts.append({'type': 'text', 'quoted': False, 'text': text})
    return {
        'msgid': msgid,
        'chatid': owner,
        'sender': owner,
        'received_at': '2026-12-06T05:10:00Z',
        'chattype': 'single',
        'msgtype': 'mixed' if (text and attachments) else ('text' if text else 'file'),
        'parts': parts,
        'attachments': attachments or [],
        'bot_channel': bot_channel,
        'delivery': 'pending',
    }


def _create_mock_statev2(db_path: Path):
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE projection_projects (
            project_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            workspace_root TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            deleted_at TEXT,
            archived_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            title TEXT NOT NULL,
            default_provider TEXT NOT NULL DEFAULT 'antigravity',
            runtime_mode TEXT NOT NULL DEFAULT 'full-access',
            interaction_mode TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            archived_at TEXT,
            deleted_at TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            provider TEXT NOT NULL DEFAULT 'antigravity',
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            completed_at TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            request_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            status TEXT NOT NULL
        );
    """)
    conn.execute("INSERT INTO projection_projects(project_id, title) VALUES('proj-1', 'ExampleProject')")
    conn.execute("INSERT INTO projection_projects(project_id, title, deleted_at) VALUES('proj-del', 'DeletedProj', '2026-12-01T00:00:00Z')")
    conn.execute("INSERT INTO projection_projects(project_id, title, archived_at) VALUES('proj-arch', 'ArchivedProj', '2026-12-01T00:00:00Z')")

    # 1. Active running thread
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('tid-running-001', 'proj-1', '排查登录超时', '2026-12-06T05:10:00Z', '{}'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, status, requested_at, completed_at) VALUES(?,?,?,?,?,?)",
        ('run-r1', 'tid-running-001', 1, 'running', '2026-12-06T05:09:00Z', None),
    )

    # 2. Completed idle thread with pending request
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('tid-pending-002', 'proj-1', '修复构建脚本', '2026-12-06T05:05:00Z', '{}'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, status, requested_at, completed_at) VALUES(?,?,?,?,?,?)",
        ('run-p1', 'tid-pending-002', 1, 'completed', '2026-12-06T05:00:00Z', '2026-12-06T05:05:00Z'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runtime_requests(request_id, thread_id, status) VALUES('req-1', 'tid-pending-002', 'pending')"
    )

    # Excluded threads:
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('thread:subagent:abc', 'proj-1', 'Subagent 1', '2026-12-06T05:11:00Z', '{}'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('thread:delegated-task:xyz', 'proj-1', 'Delegated 1', '2026-12-06T05:11:00Z', '{}'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('tid-sub-json-direct', 'proj-1', 'Subagent JSON direct', '2026-12-06T05:11:00Z', json.dumps({'relationshipToParent': 'subagent'})),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('tid-sub-json-lineage', 'proj-1', 'Subagent lineage', '2026-12-06T05:11:00Z', json.dumps({'lineage': {'relationshipToParent': 'subagent'}})),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, deleted_at) VALUES(?,?,?,?,?)",
        ('tid-deleted', 'proj-1', 'Deleted Thread', '2026-12-06T05:11:00Z', '2026-12-06T05:12:00Z'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, archived_at) VALUES(?,?,?,?,?)",
        ('tid-archived', 'proj-1', 'Archived Thread', '2026-12-06T05:11:00Z', '2026-12-06T05:12:00Z'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at) VALUES(?,?,?,?)",
        ('tid-proj-del', 'proj-del', 'Thread in deleted proj', '2026-12-06T05:11:00Z'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at) VALUES(?,?,?,?)",
        ('tid-proj-arch', 'proj-arch', 'Thread in archived proj', '2026-12-06T05:11:00Z'),
    )
    conn.commit()
    conn.close()


class FocusChatCommandParsingTests(unittest.TestCase):
    def test_positive_commands(self):
        cases = [
            ('【对话】', ('list', '12')),
            ('【会话】', ('list', '12')),
            ('【列表】', ('list', '12')),
            ('【对话列表】', ('list', '12')),
            ('【会话列表】', ('list', '12')),
            ('/ls', ('list', '12')),
            ('/LS all', ('list', '25')),
            ('【对话】全部', ('list', '25')),
            ('/list 8', ('list', '8')),
            ('切 1', ('switch', '1')),
            ('切1', ('switch', '1')),
            ('切换 2', ('switch', '2')),
            ('切换12', ('switch', '12')),
            ('【切 1】', ('switch', '1')),
            ('【切1】', ('switch', '1')),
            ('【切换 39453076-dae6】', ('switch', '39453076-dae6')),
            ('【进入 3】', ('switch', '3')),
            ('【看 2】', ('switch', '2')),
            ('【看2】', ('switch', '2')),
            ('【看 39453076-dae6】', ('switch', '39453076-dae6')),
            ('看 2', ('switch', '2')),
            ('看2', ('switch', '2')),
            ('/use 3', ('switch', '3')),
            ('/switch mcp:12345678', ('switch', 'mcp:12345678')),
            ('/view 39453076', ('switch', '39453076')),
            ('【记录】', ('log', '4')),
            ('【历史】', ('log', '4')),
            ('【历史】10', ('log', '10')),
            ('【上下文】', ('log', '4')),
            ('/log', ('log', '4')),
            ('/log 8', ('log', '8')),
            ('【记录 完整】', ('log', '4:full')),
            ('/log full', ('log', '4:full')),
            ('/log 完整', ('log', '4:full')),
            ('/log 6 full', ('log', '6:full')),
            ('【记录 6 完整】', ('log', '6:full')),
            ('/log 2 完整', ('log', '2:full')),
            ('/log full 6', ('log', '6:full')),
            ('【记录 完整 6】', ('log', '6:full')),
            ('/history', ('log', '4')),
            ('/history 12', ('log', '12')),
            ('【当前】', ('who', '')),
            ('【当前对话】', ('who', '')),
            ('/who', ('who', '')),
            ('【停】', ('stop', '')),
            ('【停止】', ('stop', '')),
            ('【中断】', ('stop', '')),
            ('/stop', ('stop', '')),
            ('/cancel', ('stop', '')),
            ('【退出】', ('exit', '')),
            ('【退出对话】', ('exit', '')),
            ('/exit', ('exit', '')),
            ('/unfocus', ('exit', '')),
            ('【帮助】', ('help', '')),
            ('/help', ('help', '')),
            ('/new 帮我查一下', ('new', '帮我查一下')),
            ('【新对话】帮我看下 xxx', ('new', '帮我看下 xxx')),
            ('【新对话】【模型：gemini-4-neon high】xxx', ('new', '【模型：gemini-4-neon high】xxx')),
            ('/new', ('new', '')),
            ('【新对话】', ('new', '')),
            ('【新开】', ('new', '')),
            ('/update', ('update', 'apply')),
            ('/UPDATE', ('update', 'apply')),
            ('【更新】', ('update', 'apply')),
            ('【更新版本】', ('update', 'apply')),
            ('/update check', ('update', 'check')),
            ('/update status', ('update', 'check')),
            ('【检查更新】', ('update', 'check')),
            ('/update force', ('update', 'force')),
            ('【强制更新】', ('update', 'force')),
            ('/version', ('version', '')),
            ('/ver', ('version', '')),
            ('【版本】', ('version', '')),
            ('【当前版本】', ('version', '')),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(focus_chat.parse_command(text), expected)

    def test_negative_normal_chinese_sentences(self):
        non_commands = [
            '看一下这个bug',
            '看下这个日志',
            '切一下分支',
            '切换一下账号',
            '看 39453076-abcd',
            '看 1 个文件',
            '切 1 个分支',
            '退出游戏看看',
            '停止服务了吗',
            '/news 今天有什么消息',
            '帮我【对话】一下',
            '【新任务】帮我查一下',
            '新开：做个工具',
            '/log 0',
            '/log foo',
            '/logfull',
            '【记录】随便写点',
            '更新一下这个脚本',
            '帮我【更新】一下',
            '/update foo',
            '/updated',
            '检查更新吧',
            '版本是多少',
            '/versions',
        ]
        for text in non_commands:
            with self.subTest(text=text):
                self.assertEqual(focus_chat.parse_command(text), (None, None))


class FocusChatFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = _setup_owner_root(self.root)
        self.statev2 = self.root / 'statev2.sqlite'
        _create_mock_statev2(self.statev2)
        self.sent_cards = []
        self.sent_template_cards = []

    def tearDown(self):
        self.tmp.cleanup()

    def _mock_projection(self, _root):
        conn = sqlite3.connect(self.statev2.resolve().as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _mock_send_markdown(self, _root, chatid, text):
        self.sent_cards.append((chatid, text))
        return {'success': True, 'errcode': 0}

    def _mock_send_template_card(self, _root, chatid, card):
        self.sent_template_cards.append((chatid, card))
        return {'success': True, 'errcode': 0}

    def test_list_recent_threads_sql_filtering(self):
        with mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection):
            threads = focus_chat.list_recent_threads(self.root, limit=12)
        tids = [t['thread_id'] for t in threads]
        self.assertEqual(tids, ['tid-running-001', 'tid-pending-002'])
        self.assertEqual(threads[0]['status'], 'running')
        self.assertFalse(threads[0]['has_pending'])
        self.assertEqual(threads[1]['status'], 'completed')
        self.assertTrue(threads[1]['has_pending'])

    def test_full_list_switch_subscribe_followup_stop_exit_and_escapes(self):
        threads_state = {
            'tid-running-001': {
                'thread': {
                    'threadId': 'tid-running-001',
                    'projectId': 'proj-1',
                    'title': '排查登录超时',
                    'status': 'running',
                    'latestRunId': 'run-r1',
                    'activeRunId': 'run-r1',
                    'runCount': 1,
                    'pendingRequestCount': 0,
                    'pendingBackgroundTasks': [],
                    'blockedOnThreadWait': False,
                },
                'messages': [
                    {'role': 'user', 'runId': 'run-r1', 'text': '登录接口总是 504'},
                    {'role': 'assistant', 'runId': 'run-r1', 'text': '正在抓包排查网关超时...'},
                ],
                'error': None,
            },
        }
        send_calls = []
        interrupt_calls = []

        def fake_show(_root, tid, messages=6, timeout=20):
            return json.loads(json.dumps(threads_state[tid]))

        def fake_send(_root, tid, prompt, wait=False, timeout=45, mode="auto"):
            send_calls.append((tid, prompt, wait))
            return {'exit_code': 0, 'thread_id': tid, 'run_id': 'run-r2'}

        def fake_interrupt(_root, tid, run_id):
            interrupt_calls.append((tid, run_id))
            return {'ok': True}

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=fake_show),
            mock.patch.object(t3_client, 'send_message', side_effect=fake_send),
            mock.patch.object(t3_client, 'interrupt_run', side_effect=fake_interrupt),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_template_card', side_effect=self._mock_send_template_card),
        ):
            # 1. 【对话】 sends vote_interaction card & populates focus_listings
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-list-1', '【对话】')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-list-1', '【对话】'), item, 1000.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.sent_cards), 0)
            self.assertEqual(len(self.sent_template_cards), 1)
            card_chat, vote_card = self.sent_template_cards[0]
            self.assertEqual(card_chat, self.owner)
            self.assertEqual(vote_card['card_type'], 'vote_interaction')
            self.assertTrue(vote_card['task_id'].startswith('focus_ls_'))
            self.assertEqual(vote_card['checkbox']['question_key'], 'focus_pick_thread')
            self.assertEqual(vote_card['checkbox']['mode'], 0)
            self.assertEqual(vote_card['submit_button'], {'text': '切入所选对话', 'key': 'focus_switch_thread'})
            opts = vote_card['checkbox']['option_list']
            self.assertEqual([o['id'] for o in opts], ['tid-running-001', 'tid-pending-002'])
            self.assertEqual([o['is_checked'] for o in opts], [True, False])
            for o in opts:
                self.assertLessEqual(len(o['text']), 50)
            self.assertIn('排查登录超时', opts[0]['text'])
            self.assertIn('修复构建脚本', opts[1]['text'])
            with business_queue.db(self.root) as c:
                listings = c.execute('SELECT slot, thread_id FROM focus_listings ORDER BY slot').fetchall()
            self.assertEqual([(r['slot'], r['thread_id']) for r in listings], [(1, 'tid-running-001'), (2, 'tid-pending-002')])

            # 2. 切 1 sets focus_sessions, shows history, auto-subscribes because running
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-sw-1', '切 1')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-sw-1', '切 1'), item, 1001.0)
            has_waiting = focus_chat.process_once(self.root)
            self.assertTrue(has_waiting)
            self.assertIn('已切入对话：排查登录超时', self.sent_cards[0][1])
            self.assertIn('正在运行中，完成后会自动把回复推送给你', self.sent_cards[0][1])

            # Running thread completes and settles after 2s debounce
            self.sent_cards.clear()
            threads_state['tid-running-001']['thread'].update({
                'status': 'completed',
                'activeRunId': None,
            })
            threads_state['tid-running-001']['messages'].append(
                {'role': 'assistant', 'runId': 'run-r1', 'text': '已定位到上游 DNS 解析超时。'}
            )
            fake_clock = [2000.0]
            with mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]):
                focus_chat.process_once(self.root)
                self.assertEqual(len(self.sent_cards), 0)  # waiting for 2.0s debounce
                fake_clock[0] = 2002.5
                has_waiting = focus_chat.process_once(self.root)
            self.assertFalse(has_waiting)
            self.assertEqual(len(self.sent_cards), 1)
            self.assertNotIn('正在抓包排查网关超时...', self.sent_cards[0][1])
            self.assertIn('已定位到上游 DNS 解析超时。', self.sent_cards[0][1])

            # 3. Plain follow-up message with attachment routes to focus_turns without quoting
            self.sent_cards.clear()
            att = {'type': 'file', 'state': 'downloaded', 'local_path': r'C:\tmp\trace.log'}
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-follow-1', '看一下这个日志', attachments=[att])
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-follow-1', '看一下这个日志', attachments=[att]), item, 2005.0)
            has_waiting = focus_chat.process_once(self.root)
            self.assertTrue(has_waiting)
            self.assertEqual(len(send_calls), 1)
            self.assertEqual(send_calls[0][0], 'tid-running-001')
            self.assertIn('看一下这个日志', send_calls[0][1])
            self.assertIn(r'C:\tmp\trace.log', send_calls[0][1])
            self.assertFalse(send_calls[0][2])  # wait=False
            self.assertEqual(self.sent_cards[0][1], '💬 已发至「排查登录超时」，处理中...')

            # Simulated run-r2 completion
            self.sent_cards.clear()
            threads_state['tid-running-001']['thread'].update({
                'latestRunId': 'run-r2',
                'runCount': 2,
                'status': 'completed',
                'activeRunId': None,
            })
            threads_state['tid-running-001']['messages'].extend([
                {'role': 'user', 'runId': 'run-r2', 'text': '看一下这个日志'},
                {'role': 'assistant', 'runId': 'run-r2', 'text': '日志显示连接池耗尽。'},
            ])
            with mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]):
                fake_clock[0] = 2010.0
                focus_chat.process_once(self.root)
                self.assertEqual(len(self.sent_cards), 0)
                fake_clock[0] = 2012.2
                focus_chat.process_once(self.root)
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('日志显示连接池耗尽。', self.sent_cards[0][1])

            # 4. Escape hatches while focused:
            # 4a. Stale open clarification must NOT hijack bare "确认", while 【答复 Q-1234】 does!
            with business_queue.db(self.root, True) as c:
                case_item = _make_item(self.owner, 'm-old-task', '旧任务')
                business_queue.insert_source(c, case_item)
                old_cid = business_queue.make_case(c, case_item, 't3')
                clarifications.open_question(
                    c, old_cid, thread_id=None, chat=self.owner, sender=self.owner,
                    origin='pregate', reason='选哪一个', questions=['A 还是 B'], now=100.0,
                )
                # Bare "确认" goes to focus_chat, NOT clarifications!
                item_confirm = _make_item(self.owner, 'm-confirm-focus', '继续看一下这个日志')
                business_queue.insert_source(c, item_confirm)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-confirm-focus', '确认'), item_confirm, 2020.0)
                self.assertTrue(c.execute("SELECT 1 FROM focus_turns WHERE msgid='m-confirm-focus'").fetchone())
                self.assertEqual(c.execute("SELECT state FROM clarifications WHERE case_id=?", (old_cid,)).fetchone()['state'], 'open')

                # Explicit 【看状态】 escapes to status_board
                item_sb = _make_item(self.owner, 'm-sb-1', '【看状态】')
                business_queue.insert_source(c, item_sb)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-sb-1', '【看状态】'), item_sb, 2021.0)
                self.assertTrue(c.execute('SELECT 1 FROM status_board_commands').fetchone())

                # Explicit 【新任务】 escapes to normal Feiyu task
                item_newtask = _make_item(self.owner, 'm-newtask-1', '【新任务】帮我检查配置')
                business_queue.insert_source(c, item_newtask)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-newtask-1', '【新任务】帮我检查配置'), item_newtask, 2022.0)
                self.assertTrue(c.execute("SELECT 1 FROM cases WHERE anchor='m-newtask-1' AND category='work'").fetchone())

            # 4c. Quoted A-XXXX ask escapes to agent_relay
            agent_relay.register_ask(
                self.root, thread_id='tid-other-999', body='请问是否继续？\n\n—— 来自 Agent〔A-BEEF〕 · 测试 | threadId: tid-other-999',
                chatid=self.owner, session_code='A-BEEF', title='测试', bot_channel='private_bot',
            )
            with business_queue.db(self.root, True) as c:
                item_ask_reply = _make_item(
                    self.owner, 'm-ask-reply', '继续执行',
                    quotes=['请问是否继续？\n\n—— 来自 Agent〔A-BEEF〕 · 测试 | threadId: tid-other-999'],
                )
                business_queue.insert_source(c, item_ask_reply)
                business_queue.ingest_new(
                    c, self.root,
                    _make_row(self.owner, 'm-ask-reply', '继续执行', quotes=['请问是否继续？\n\n—— 来自 Agent〔A-BEEF〕 · 测试 | threadId: tid-other-999']),
                    item_ask_reply, 2023.0,
                )
                self.assertTrue(c.execute("SELECT 1 FROM agent_relay_forwards WHERE mid='m-ask-reply'").fetchone())

                # Explicit 【答复 Q-XXXX】 still answers the open clarification while focused
                qid = c.execute("SELECT qid FROM clarifications WHERE case_id=?", (old_cid,)).fetchone()['qid']
                item_clar = _make_item(self.owner, 'm-clar-explicit', f'【答复 {qid}】选A')
                business_queue.insert_source(c, item_clar)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-clar-explicit', f'【答复 {qid}】选A'), item_clar, 2024.0)
                self.assertEqual(c.execute("SELECT state FROM clarifications WHERE qid=?", (qid,)).fetchone()['state'], 'answered')

            # 4d. /who and /log commands while focused (plus m-confirm-focus queued send)
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                for mid, txt, ts in (('m-who-1', '/who', 2024.2), ('m-log-1', '/log 4', 2024.4)):
                    it = _make_item(self.owner, mid, txt)
                    business_queue.insert_source(c, it)
                    business_queue.ingest_new(c, self.root, _make_row(self.owner, mid, txt), it, ts)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.sent_cards), 3)
            self.assertIn('当前聚焦：排查登录超时', self.sent_cards[0][1])
            self.assertNotIn('💡', self.sent_cards[0][1])
            self.assertIn('最近 4 条（精简）', self.sent_cards[1][1])
            self.assertNotIn('💡', self.sent_cards[1][1])
            self.assertIn('💬 已发至「排查登录超时」，处理中...', self.sent_cards[2][1])

            # 5. /stop calls interrupt_run
            self.sent_cards.clear()
            threads_state['tid-running-001']['thread'].update({'status': 'running', 'activeRunId': 'run-r3'})
            with business_queue.db(self.root, True) as c:
                item_stop = _make_item(self.owner, 'm-stop-1', '/stop')
                business_queue.insert_source(c, item_stop)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-stop-1', '/stop'), item_stop, 2025.0)
            focus_chat.process_once(self.root)
            self.assertEqual(interrupt_calls, [('tid-running-001', 'run-r3')])
            self.assertIn('已请求中断', self.sent_cards[-1][1])

            # 6. /exit clears focus so subsequent plain message falls back to normal Feiyu task
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                item_exit = _make_item(self.owner, 'm-exit-1', '/exit')
                business_queue.insert_source(c, item_exit)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-exit-1', '/exit'), item_exit, 2026.0)
            focus_chat.process_once(self.root)
            self.assertIn('已退出当前对话聚焦', self.sent_cards[-1][1])

            with business_queue.db(self.root, True) as c:
                item_plain = _make_item(self.owner, 'm-after-exit', '帮我整理今天的会议纪要')
                business_queue.insert_source(c, item_plain)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-after-exit', '帮我整理今天的会议纪要'), item_plain, 2027.0)
                self.assertFalse(c.execute("SELECT 1 FROM focus_turns WHERE msgid='m-after-exit'").fetchone())
                self.assertTrue(c.execute("SELECT 1 FROM cases WHERE anchor='m-after-exit' AND category='work'").fetchone())

    def test_long_reply_chunking_and_retry(self):
        long_text = '\n\n'.join(f'第{i}段：' + ('中文测试内容' * 200) for i in range(15))
        self.assertGreater(len(long_text.encode('utf-8')), 25000)
        attempts = []

        def flaky_send(_root, _chatid, chunk):
            attempts.append(chunk)
            if len(attempts) == 1:
                return {'success': False, 'errcode': -1, 'errmsg': 'transient'}
            return {'success': True, 'errcode': 0}

        with (
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=flaky_send),
            mock.patch.object(focus_chat.time, 'sleep'),
        ):
            res = focus_chat.send_markdown_chunked(self.root, self.owner, long_text)

        self.assertTrue(res['success'])
        # First chunk retried once -> delivered chunks = attempts[1:]
        delivered = attempts[1:]
        self.assertGreaterEqual(len(delivered), 2)
        for idx, chunk in enumerate(delivered, 1):
            self.assertLessEqual(len(chunk.encode('utf-8')), 20480)
            self.assertIn(f'（第 {idx}/{len(delivered)} 段）', chunk)
        reconstructed = ''.join(c.rsplit('\n\n（第 ', 1)[0] for c in delivered)
        self.assertEqual(reconstructed.replace('\n', ''), long_text.replace('\n', ''))

    def test_new_command_with_prompt_and_bare_new(self):
        started = []

        def fake_start(_root, project_id, provider, model, title, prompt, wait=False, options=None):
            started.append((project_id, provider, model, title, prompt, wait, options))
            return {'exit_code': 0, 'thread_id': f'tid-new-{len(started)}', 'run_id': f'run-n-{len(started)}'}

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'start_thread', side_effect=fake_start),
            mock.patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': 'tid-new-1', 'status': 'running', 'runCount': 1}, 'messages': []}),
            mock.patch.object(t3_client, 'live_catalog', return_value={'providers': {}, 'models': []}),
            mock.patch.object(
                private_bot_control,
                'send_template_card',
                return_value={'success': False, 'errcode': -2, 'errmsg': 'private_bot_not_authenticated'},
            ),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            # 1. /new with explicit model & prompt
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-new-1', '/new 【模型：gemini-4-neon high】分析一下崩溃栈')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-1', '/new 【模型：gemini-4-neon high】分析一下崩溃栈'), item, 3000.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(started), 1)
            self.assertEqual(started[0][1], 'antigravity')
            self.assertEqual(started[0][2], 'gemini-4-neon')
            self.assertEqual(started[0][4], '分析一下崩溃栈')
            self.assertFalse(started[0][5])  # wait=False
            with business_queue.db(self.root) as c:
                sess = c.execute('SELECT thread_id, pending_new FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
            self.assertEqual(sess['thread_id'], 'tid-new-1')
            self.assertEqual(sess['pending_new'], 0)

            # 2. Bare /new -> sets pending_new=1 -> next plain message starts tid-new-2
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                item_bare = _make_item(self.owner, 'm-new-bare', '/new')
                business_queue.insert_source(c, item_bare)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-bare', '/new'), item_bare, 3005.0)
                sess = c.execute('SELECT thread_id, pending_new FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
                self.assertIsNone(sess['thread_id'])
                self.assertEqual(sess['pending_new'], 1)
            focus_chat.process_once(self.root)
            self.assertIn('下一条消息将自动新开', self.sent_cards[-1][1])

            with business_queue.db(self.root, True) as c:
                item_next = _make_item(self.owner, 'm-new-next', '帮我写个压测脚本')
                business_queue.insert_source(c, item_next)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-next', '帮我写个压测脚本'), item_next, 3010.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(started), 2)
            self.assertEqual(started[1][4], '帮我写个压测脚本')
            with business_queue.db(self.root) as c:
                sess = c.execute('SELECT thread_id, pending_new FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
            self.assertEqual(sess['thread_id'], 'tid-new-2')
            self.assertEqual(sess['pending_new'], 0)

    def test_stale_run_timeout_and_pending_request(self):
        show_state = {
            'thread': {
                'threadId': 'tid-running-001',
                'projectId': 'proj-1',
                'title': '排查登录超时',
                'status': 'completed',
                'latestRunId': 'run-1',
                'activeRunId': None,
                'runCount': 1,
                'pendingRequestCount': 0,
                'pendingBackgroundTasks': [],
                'blockedOnThreadWait': False,
            },
            'messages': [
                {'role': 'assistant', 'runId': 'run-1', 'text': '上一轮结果'},
            ],
            'error': None,
        }
        fake_clock = [4000.0]

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=lambda *a, **kw: json.loads(json.dumps(show_state))),
            mock.patch.object(t3_client, 'send_message', return_value={'exit_code': 0, 'thread_id': 'tid-running-001', 'run_id': None}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]),
        ):
            with business_queue.db(self.root, True) as c:
                it_sw = _make_item(self.owner, 'm-sw-stale', '切 1')
                business_queue.insert_source(c, it_sw)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-sw-stale', '切 1'), it_sw, 4000.0)
            focus_chat.process_once(self.root)

            # Send follow-up that never registers a new run (>45s -> stale_run_timeout)
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_msg = _make_item(self.owner, 'm-msg-stale', '继续排查')
                business_queue.insert_source(c, it_msg)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-msg-stale', '继续排查'), it_msg, 4001.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('处理中', self.sent_cards[0][1])

            fake_clock[0] = 4020.0
            self.sent_cards.clear()
            self.assertTrue(focus_chat.process_once(self.root))
            self.assertEqual(len(self.sent_cards), 0)

            fake_clock[0] = 4046.0
            self.assertFalse(focus_chat.process_once(self.root))
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('超过 45 秒未检测到新轮次启动', self.sent_cards[0][1])

            # Pending request notification
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_req = _make_item(self.owner, 'm-msg-req', '执行修复')
                business_queue.insert_source(c, it_req)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-msg-req', '执行修复'), it_req, 4050.0)
            focus_chat.process_once(self.root)
            show_state['thread'].update({'status': 'running', 'latestRunId': 'run-2', 'activeRunId': 'run-2', 'runCount': 2, 'pendingRequestCount': 1})
            show_state['messages'].append({'role': 'assistant', 'runId': 'run-2', 'text': '是否允许写入配置？'})
            self.sent_cards.clear()
            self.assertTrue(focus_chat.process_once(self.root))
            self.assertTrue(focus_chat.process_once(self.root))
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('等待你的回复/确认', self.sent_cards[0][1])
            self.assertIn('是否允许写入配置', self.sent_cards[0][1])
            show_state['thread'].update(status='completed', activeRunId=None)
            show_state['messages'].append({'role': 'assistant', 'runId': 'run-2', 'text': '已完成核对'})
            self.assertTrue(focus_chat.process_once(self.root))
            fake_clock[0] += 3
            self.assertFalse(focus_chat.process_once(self.root))
            self.assertEqual(len(self.sent_cards), 2)
            self.assertIn('已完成核对', self.sent_cards[-1][1])

    def test_dedupe_turn_messages_and_extract_run_reply(self):
        messages = [
            {'role': 'user', 'runId': 'r1', 'text': '帮我查下报错'},
            {'role': 'assistant', 'runId': 'r1', 'text': '正在处理中...'},
            {'role': 'assistant', 'runId': 'r1', 'text': '正在读取日志...'},
            {'role': 'assistant', 'runId': 'r1', 'text': '已定位根因：配置缺失。'},
            {'role': 'user', 'runId': '', 'text': '再确认下'},
            {'role': 'assistant', 'runId': '', 'text': '检查中...'},
            {'role': 'assistant', 'runId': '', 'text': '已确认无误。'},
            {'role': 'assistant', 'runId': 'r2', 'text': '   '},
        ]
        deduped = focus_chat._dedupe_turn_messages(messages)
        self.assertEqual(
            [(m['role'], m['text']) for m in deduped],
            [
                ('user', '帮我查下报错'),
                ('assistant', '已定位根因：配置缺失。'),
                ('user', '再确认下'),
                ('assistant', '已确认无误。'),
            ],
        )
        info = {'thread': {'latestRunId': 'r1'}, 'messages': messages}
        self.assertEqual(focus_chat._extract_run_reply(info, 'r1'), '已定位根因：配置缺失。')
        self.assertEqual(focus_chat._extract_run_reply(info, 'r2'), '')
        self.assertEqual(focus_chat._extract_run_reply(info, 'r3'), '')
        messages.extend([{'role': 'user', 'runId': 'r1', 'text': '继续'},
                         {'role': 'assistant', 'runId': 'r1', 'text': '旧进度', 'phase': 'commentary'}])
        self.assertEqual(focus_chat._extract_run_reply(info, 'r1'), '')

    def test_compact_history_text_cleans_bloat(self):
        raw = (
            "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"
            "已更新 [focus_chat.py](file:///C:/workspace/WecomBridge/bridge/focus_chat.py#L10-L20)。\n\n"
            "---\n\n"
            "| 文件 | 状态 | 备注 |\n"
            "| :--- | :---: | ---: |\n"
            "| focus_chat.py | 完成 | 精简 |\n"
            "| test_focus_chat.py | 通过 | 新增用例 |\n\n"
            "===\n\n"
            "长代码块：\n"
            "```python\n"
            "line1 = 1\n"
            "line2 = 2\n"
            "\n"
            "line3 = 3\n"
            "line4 = 4\n"
            "```\n\n"
            "短命令：\n"
            "```bash\n"
            "python -m unittest -v\n"
            "```\n\n\n\n"
            "<<<FEIYU_JSON>>>\n"
            '{"action": "COMPLETED"}\n'
            "<<<END_FEIYU_JSON>>>\n"
        )
        cleaned = focus_chat._compact_history_text(raw)
        self.assertNotIn('[T3 Code:', cleaned)
        self.assertNotIn('file:///', cleaned)
        self.assertIn('已更新 focus_chat.py。', cleaned)
        self.assertNotIn('| :---', cleaned)
        self.assertNotIn('\n---\n', cleaned)
        self.assertNotIn('\n===\n', cleaned)
        self.assertIn('文件 · 状态 · 备注', cleaned)
        self.assertIn('focus_chat.py · 完成 · 精简', cleaned)
        self.assertIn('[代码块，共 4 行]', cleaned)
        self.assertNotIn('line1 = 1', cleaned)
        self.assertIn('```bash\npython -m unittest -v\n```', cleaned)
        self.assertNotIn('FEIYU_JSON', cleaned)
        self.assertNotIn('\n\n\n', cleaned)

    def test_log_compact_vs_full_and_switch_short_id(self):
        long_code = '\n'.join(f'x_{i} = {i}' for i in range(25))
        rich_reply = (
            "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"
            "已修复 [focus_chat.py](file:///C:/repo/bridge/focus_chat.py#L1-L20) 中的历史展示问题。\n\n"
            "| 项目 | 结果 |\n"
            "| :--- | :--- |\n"
            "| 精简 | 生效 |\n\n"
            f"```python\n{long_code}\n```\n\n"
            "<<<FEIYU_JSON>>>\n{\"action\": \"COMPLETED\"}\n<<<END_FEIYU_JSON>>>"
        )
        old_user_text = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n" + ('旧问题细节' * 60)
        thread_payload = {
            'thread': {
                'threadId': '12345678-aaaa-bbbb-cccc-ddddeeeeffff',
                'projectId': 'proj-1',
                'title': '优化手机端日志输出',
                'status': 'completed',
                'latestRunId': 'run-2',
                'activeRunId': None,
                'runCount': 2,
                'pendingRequestCount': 0,
            },
            'messages': [
                {'role': 'user', 'runId': 'run-1', 'text': old_user_text},
                {'role': 'assistant', 'runId': 'run-1', 'text': '正在处理中...'},
                {'role': 'assistant', 'runId': 'run-1', 'text': '第一轮完成。'},
                {'role': 'user', 'runId': 'run-2', 'text': '请精简展示'},
                {'role': 'assistant', 'runId': 'run-2', 'text': '正在整理输出...'},
                {'role': 'assistant', 'runId': 'run-2', 'text': rich_reply},
            ],
            'error': None,
        }
        show_calls = []

        def fake_show(_root, tid, messages=6, timeout=20):
            show_calls.append((tid, messages))
            return json.loads(json.dumps(thread_payload))

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=fake_show),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            # Switch directly by thread id
            with business_queue.db(self.root, True) as c:
                it_sw = _make_item(self.owner, 'm-sw-tid', '切 12345678-aaaa-bbbb-cccc-ddddeeeeffff')
                business_queue.insert_source(c, it_sw)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-sw-tid', '切 12345678-aaaa-bbbb-cccc-ddddeeeeffff'), it_sw, 5000.0)
            focus_chat.process_once(self.root)
            sw_card = self.sent_cards[-1][1]
            self.assertEqual(show_calls[-1][1], 12)
            self.assertIn('`12345678`', sw_card)
            self.assertNotIn('12345678-aaaa-bbbb-cccc-ddddeeeeffff', sw_card)
            self.assertNotIn('💬 直接发消息继续聊', sw_card)
            self.assertNotIn('正在处理中...', sw_card)
            self.assertNotIn('正在整理输出...', sw_card)
            self.assertIn('[代码块，共 25 行]', sw_card)

            # /log (default 4, compact)
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_log = _make_item(self.owner, 'm-log-compact', '/log')
                business_queue.insert_source(c, it_log)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-log-compact', '/log'), it_log, 5001.0)
            focus_chat.process_once(self.root)
            compact_card = self.sent_cards[-1][1]
            self.assertEqual(show_calls[-1][1], 12)
            self.assertIn('最近 4 条（精简）', compact_card)
            self.assertNotIn('💡', compact_card)
            self.assertIn('[代码块，共 25 行]', compact_card)
            self.assertNotIn('file:///', compact_card)

            # /log 8 -> fetches min(32, max(12, 8*3)) = 24
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_log8 = _make_item(self.owner, 'm-log-8', '/log 8')
                business_queue.insert_source(c, it_log8)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-log-8', '/log 8'), it_log8, 5002.0)
            focus_chat.process_once(self.root)
            self.assertEqual(show_calls[-1][1], 24)
            self.assertIn('最近 8 条（精简）', self.sent_cards[-1][1])

            # /log 完整 -> keeps code block & file:/// link, omits compact tip
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_full1 = _make_item(self.owner, 'm-log-full1', '/log 完整')
                business_queue.insert_source(c, it_full1)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-log-full1', '/log 完整'), it_full1, 5003.0)
            focus_chat.process_once(self.root)
            full_card = self.sent_cards[-1][1]
            self.assertIn('最近 4 条（完整）', full_card)
            self.assertNotIn('💡 发 /log 完整 查看原文', full_card)
            self.assertIn('file:///C:/repo/bridge/focus_chat.py#L1-L20', full_card)
            self.assertIn('x_24 = 24', full_card)
            self.assertNotIn('[T3 Code:', full_card)
            self.assertNotIn('FEIYU_JSON', full_card)
            self.assertGreater(len(full_card), len(compact_card))

            # /log 2 完整 -> only 2 deduped messages in full mode
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_full2 = _make_item(self.owner, 'm-log-full2', '/log 2 完整')
                business_queue.insert_source(c, it_full2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-log-full2', '/log 2 完整'), it_full2, 5004.0)
            focus_chat.process_once(self.root)
            full2_card = self.sent_cards[-1][1]
            self.assertIn('最近 2 条（完整）', full2_card)
            self.assertIn('请精简展示', full2_card)
            self.assertNotIn('第一轮完成。', full2_card)

    def test_list_vote_card_cleans_prefix_checks_active_and_markdown_fallback(self):
        conn = sqlite3.connect(self.statev2)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
            (
                'tid-legacy-prefix',
                'proj-1',
                '肥鱼〔a1b2c3d4〕 ·   处理一个超长超长超长超长超长超长超长超长超长的对话标题   ',
                '2026-12-06T05:10:30Z',
                '{}',
            ),
        )
        conn.commit()
        conn.close()

        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(
                c, self.owner, 'private_bot', 'tid-pending-002', '修复构建脚本', 'ExampleProject', 'run-p1', 1000.0,
            )

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(private_bot_control, 'send_template_card', side_effect=self._mock_send_template_card),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-list-card-clean', '【对话】')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-list-card-clean', '【对话】'), item, 1001.0)
            focus_chat.process_once(self.root)

        self.assertEqual(len(self.sent_cards), 0)
        self.assertEqual(len(self.sent_template_cards), 1)
        opts = self.sent_template_cards[0][1]['checkbox']['option_list']
        self.assertEqual([o['id'] for o in opts], ['tid-legacy-prefix', 'tid-running-001', 'tid-pending-002'])
        self.assertNotIn('肥鱼〔', opts[0]['text'])
        self.assertIn('处理一个超长', opts[0]['text'])
        for o in opts:
            self.assertLessEqual(len(o['text']), 50)
        self.assertFalse(opts[0]['is_checked'])
        self.assertFalse(opts[1]['is_checked'])
        self.assertTrue(opts[2]['is_checked'])
        self.assertIn('[当前] 修复构建脚本', opts[2]['text'])

        # Fallback to markdown when send_template_card fails
        self.sent_template_cards.clear()
        self.sent_cards.clear()
        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(
                private_bot_control,
                'send_template_card',
                return_value={'success': False, 'errcode': -2, 'errmsg': 'private_bot_not_authenticated'},
            ),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item2 = _make_item(self.owner, 'm-list-fallback', '/ls')
                business_queue.insert_source(c, item2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-list-fallback', '/ls'), item2, 1002.0)
            focus_chat.process_once(self.root)

        self.assertEqual(len(self.sent_cards), 1)
        self.assertIn('最近 T3 对话', self.sent_cards[0][1])
        self.assertIn('修复构建脚本', self.sent_cards[0][1])

    def test_immutable_card_list_and_owner_scope(self):
        rows = [{'thread_id': 'agy:old', 'title':'first', 'status':'idle', 'updated_at':'', 'has_pending':False}]
        card = focus_chat._build_list_vote_card(rows, None, 1000)
        opt = card['checkbox']['option_list'][0]['id']
        with business_queue.db(self.root, True) as c:
            cards.register(c,'focus_list','private_bot',self.owner,'list',card,{'listing':{opt:'agy:old'}})
            c.execute("INSERT INTO focus_listings VALUES(?,1,'other','new','project',1001)",(self.owner,))
        ev = dict(chattype='single', chatid=self.owner, sender=self.owner, task_id=card['task_id'],
                  bot_channel='private_bot', event_key='focus_switch_thread', selected_ids=[opt])
        for invalid in [dict(sender='intruder'),dict(bot_channel='feiyu'),dict(chattype='group'),dict(task_id='unknown')]:
            self.assertFalse(cards.consume(self.root,{**ev,**invalid}))
        self.assertTrue(cards.consume(self.root,ev))
        self.assertFalse(cards.consume(self.root,ev))
        with business_queue.db(self.root) as c:
            self.assertEqual(c.execute('SELECT arg FROM focus_commands').fetchone()[0],'agy:old')

    def test_bare_new_sends_multiple_interaction_card_and_fallback(self):
        conn = sqlite3.connect(self.statev2)
        conn.execute("INSERT INTO projection_projects(project_id, title) VALUES('proj-2', 'BackendAPI')")
        conn.commit()
        conn.close()

        catalog = {
            'providers': {'antigravity': {'id': 'antigravity'}, 'codex': {'id': 'codex'}},
            'models': [
                {'provider': 'codex', 'id': 'gpt-6.2-astra', 'option_id': 'reasoningEffort', 'efforts': ['low', 'medium', 'high', 'xhigh']},
                {'provider': 'antigravity', 'id': 'gemini-4-hydrogen', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high']},
                {'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high']},
                {'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high']},  # duplicate
            ],
        }
        cfg_data = {
            'enabled': True,
            'engine': 't3',
            't3_project_id': 'proj-1',
            't3_project_title': 'ExampleProject',
            'entry_model': {'provider': 'antigravity', 'model': 'gemini-4-hydrogen', 'effort': 'medium'},
            'escalation_model': {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'},
        }
        (self.root / 't3-bridge-config.json').write_text(json.dumps(cfg_data), encoding='utf-8')

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'live_catalog', return_value=catalog),
            mock.patch.object(private_bot_control, 'send_template_card', side_effect=self._mock_send_template_card),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-bare-card', '/new')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-bare-card', '/new'), item, 6000.0)
            focus_chat.process_once(self.root)

        self.assertEqual(len(self.sent_cards), 0)
        self.assertEqual(len(self.sent_template_cards), 1)
        chatid, card = self.sent_template_cards[0]
        self.assertEqual(chatid, self.owner)
        self.assertEqual(card['card_type'], 'multiple_interaction')
        self.assertTrue(card['task_id'].startswith('focus_new_'))
        self.assertEqual(card['main_title'], {'title': '新建 T3 对话'})
        self.assertEqual(card['submit_button'], {'text': '确认并准备开聊', 'key': 'focus_new_submit'})

        selects = {s['question_key']: s for s in card['select_list']}
        self.assertEqual(list(selects.keys()), ['new_project', 'new_model', 'new_effort'])

        # Dropdown 1: new_project
        self.assertEqual(selects['new_project']['title'], '项目')
        self.assertEqual(selects['new_project']['selected_id'], 'proj-1')
        self.assertEqual([o['id'] for o in selects['new_project']['option_list']], ['proj-1', 'proj-2'])

        with business_queue.db(self.root) as c:
            maps = json.loads(c.execute('SELECT payload_json FROM interactive_cards WHERE task_id=?',(card['task_id'],)).fetchone()[0])['maps']
        self.assertEqual(maps['new_model'][selects['new_model']['selected_id']], 'antigravity::gemini-4-neon')
        self.assertEqual(list(maps['new_model'].values()),
                         ['antigravity::gemini-4-neon','antigravity::gemini-4-hydrogen','codex::gpt-6.2-astra'])
        # Dropdown 3: new_effort
        self.assertEqual(selects['new_effort']['title'], '思考档位')
        self.assertEqual(selects['new_effort']['selected_id'], 'high')
        self.assertEqual(
            [o['id'] for o in selects['new_effort']['option_list']],
            ['default', 'low', 'medium', 'high', 'xhigh'],
        )

        # Fallback to markdown when send_template_card fails
        self.sent_template_cards.clear()
        self.sent_cards.clear()
        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'live_catalog', return_value=catalog),
            mock.patch.object(
                private_bot_control,
                'send_template_card',
                return_value={'success': False, 'errcode': -2, 'errmsg': 'private_bot_not_authenticated'},
            ),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item2 = _make_item(self.owner, 'm-bare-fallback', '【新对话】')
                business_queue.insert_source(c, item2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-bare-fallback', '【新对话】'), item2, 6001.0)
            focus_chat.process_once(self.root)

        self.assertEqual(len(self.sent_cards), 1)
        self.assertIn('下一条消息将自动新开一个 T3 对话并切入', self.sent_cards[0][1])

    def test_new_card_submit_wecom_wire_format_and_starts_selected_thread(self):
        conn = sqlite3.connect(self.statev2)
        conn.execute("INSERT INTO projection_projects(project_id, title) VALUES('proj-2', 'BackendAPI')")
        conn.commit()
        conn.close()

        catalog = {
            'providers': {'antigravity': {'id': 'antigravity'}, 'codex': {'id': 'codex'}},
            'models': [
                {'provider': 'codex', 'id': 'gpt-6.2-astra', 'option_id': 'reasoningEffort', 'efforts': ['low', 'medium', 'high', 'xhigh']},
                {'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high']},
                {'provider': 'antigravity', 'id': 'gemini-pro-orchestrator', 'option_id': None, 'efforts': []},
                {'provider': 'antigravity', 'id': 'claude-opus-5-5', 'option_id': 'thought_level', 'efforts': ['low', 'medium', 'high']},
            ],
        }
        started = []

        def fake_start(_root, project_id, provider, model, title, prompt, wait=False, options=None):
            started.append((project_id, provider, model, title, prompt, wait, options))
            return {'exit_code': 0, 'thread_id': f'tid-picked-{len(started)}', 'run_id': f'run-p-{len(started)}'}

        card_dir = self.root / 'card-events'
        card_dir.mkdir(parents=True, exist_ok=True)
        wire_event = {
            'received_at': '2026-12-06T10:00:00Z',
            'bot_channel': 'private_bot',
            'msgid': 'msgid_new_submit_1',
            'chattype': 'single',
            'chatid': self.owner,
            'sender': self.owner,
            'event': {
                'eventtype': 'template_card_event',
                'template_card_event': {
                    'card_type': 'multiple_interaction',
                    'event_key': 'focus_new_submit',
                    'task_id': 'focus_new_1796550000_abcd',
                    'selected_items': {
                        'selected_item': [
                            {'question_key': 'new_project', 'option_ids': {'option_id': ['proj-2']}},
                            {'question_key': 'new_model', 'option_ids': {'option_id': ['codex::gpt-6.2-astra']}},
                            {'question_key': 'new_effort', 'option_ids': {'option_id': ['xhigh']}},
                        ],
                    },
                },
            },
        }
        def submit(event):
            card = focus_chat._build_new_thread_card(self.root, time.time())
            with business_queue.db(self.root, True) as c:
                wire = cards.register(c,'focus_new','private_bot',self.owner,card['task_id'],card)
                mapping = json.loads(c.execute('SELECT payload_json FROM interactive_cards WHERE task_id=?',(wire['task_id'],)).fetchone()[0])['maps']
            selected = {}
            for answer in event['event']['template_card_event']['selected_items']['selected_item']:
                key = answer['question_key']
                value = answer['option_ids']['option_id'][0]
                selected[key] = [next(k for k,v in mapping[key].items() if v == value)]
            self.assertTrue(cards.consume(self.root,dict(event,task_id=wire['task_id'],
                                event_key='focus_new_submit',selected_map=selected)))

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'live_catalog', return_value=catalog),
            mock.patch.object(t3_client, 'start_thread', side_effect=fake_start),
            mock.patch.object(t3_client, 'show_thread', return_value={'thread': {'threadId': 'tid-picked', 'status': 'running', 'runCount': 1}, 'messages': []}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            submit(wire_event)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.sent_cards), 1)
            conf = self.sent_cards[0][1]
            self.assertIn('已选定', conf)
            self.assertIn('BackendAPI', conf)
            self.assertIn('gpt-6.2-astra', conf)
            self.assertIn('超高 (xhigh)', conf)
            self.assertNotIn('💡', conf)

            with business_queue.db(self.root) as c:
                sess = c.execute('SELECT pending_new, pending_new_spec_json, project_title FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
            self.assertEqual(sess['pending_new'], 1)
            self.assertEqual(sess['project_title'], 'BackendAPI')
            self.assertEqual(
                json.loads(sess['pending_new_spec_json']),
                {'project_id': 'proj-2', 'provider': 'codex', 'model': 'gpt-6.2-astra', 'effort': 'xhigh'},
            )

            # Plain message consumes pending_new_spec_json and calls start_thread with exact selections
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                it_msg = _make_item(self.owner, 'm-start-picked', '帮我重构认证模块')
                business_queue.insert_source(c, it_msg)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-start-picked', '帮我重构认证模块'), it_msg, 6100.0)
            focus_chat.process_once(self.root)

            self.assertEqual(len(started), 1)
            self.assertEqual(started[0][0], 'proj-2')
            self.assertEqual(started[0][1], 'codex')
            self.assertEqual(started[0][2], 'gpt-6.2-astra')
            self.assertEqual(started[0][4], '帮我重构认证模块')
            self.assertFalse(started[0][5])
            self.assertEqual(started[0][6], {'reasoningEffort': 'xhigh'})

            with business_queue.db(self.root) as c:
                sess2 = c.execute('SELECT pending_new, pending_new_spec_json, thread_id FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
            self.assertEqual(sess2['pending_new'], 0)
            self.assertIsNone(sess2['pending_new_spec_json'])
            self.assertEqual(sess2['thread_id'], 'tid-picked-1')

            # Graceful effort fallback: model with efforts=[] never fails thread creation
            wire_no_effort = json.loads(json.dumps(wire_event))
            wire_no_effort['msgid'] = 'msgid_new_submit_2'
            wire_no_effort['event']['template_card_event']['selected_items']['selected_item'][1] = {
                'question_key': 'new_model', 'option_ids': {'option_id': ['antigravity::gemini-pro-orchestrator']},
            }
            submit(wire_no_effort)
            focus_chat.process_once(self.root)
            with business_queue.db(self.root, True) as c:
                it_msg2 = _make_item(self.owner, 'm-start-noeff', '编排检查')
                business_queue.insert_source(c, it_msg2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-start-noeff', '编排检查'), it_msg2, 6200.0)
            focus_chat.process_once(self.root)
            self.assertEqual(started[-1][1], 'antigravity')
            self.assertEqual(started[-1][2], 'gemini-pro-orchestrator')
            self.assertEqual(started[-1][6], {})

            # Graceful effort fallback: claude-opus-5-5 doesn't support xhigh -> falls back to 'high'
            wire_claude = json.loads(json.dumps(wire_event))
            wire_claude['msgid'] = 'msgid_new_submit_3'
            wire_claude['event']['template_card_event']['selected_items']['selected_item'][1] = {
                'question_key': 'new_model', 'option_ids': {'option_id': ['antigravity::claude-opus-5-5']},
            }
            submit(wire_claude)
            focus_chat.process_once(self.root)
            with business_queue.db(self.root, True) as c:
                it_msg3 = _make_item(self.owner, 'm-start-claude', '分析架构')
                business_queue.insert_source(c, it_msg3)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-start-claude', '分析架构'), it_msg3, 6300.0)
            focus_chat.process_once(self.root)
            self.assertEqual(started[-1][1], 'antigravity')
            self.assertEqual(started[-1][2], 'claude-opus-5-5')
            self.assertEqual(started[-1][6], {'thought_level': 'high'})

            # Selecting 'default' effort sends options={} while explicit 【模型：...】 overrides card model
            wire_default = json.loads(json.dumps(wire_event))
            wire_default['msgid'] = 'msgid_new_submit_4'
            wire_default['event']['template_card_event']['selected_items']['selected_item'][2] = {
                'question_key': 'new_effort', 'option_ids': {'option_id': ['default']},
            }
            submit(wire_default)
            focus_chat.process_once(self.root)
            self.assertIn('默认档位', self.sent_cards[-1][1])
            with business_queue.db(self.root, True) as c:
                it_msg4 = _make_item(self.owner, 'm-start-default', '【模型：gemini-4-neon medium】检查默认档位覆盖')
                business_queue.insert_source(c, it_msg4)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-start-default', '【模型：gemini-4-neon medium】检查默认档位覆盖'), it_msg4, 6400.0)
            focus_chat.process_once(self.root)
            self.assertEqual(started[-1][0], 'proj-2')
            self.assertEqual(started[-1][1], 'antigravity')
            self.assertEqual(started[-1][2], 'gemini-4-neon')
            self.assertEqual(started[-1][4], '检查默认档位覆盖')
            self.assertEqual(started[-1][6], {'thought_level': 'medium'})

    def test_new_card_submit_non_owner_rejected(self):
        card_dir = self.root / 'card-events'
        card_dir.mkdir(parents=True, exist_ok=True)
        bad_file = card_dir / 'bad_new_submit.json'
        bad_file.write_text(
            json.dumps({
                'bot_channel': 'private_bot',
                'msgid': 'bad_new_submit_1',
                'chattype': 'single',
                'chatid': 'NonOwnerId',
                'sender': 'NonOwnerId',
                'event': {
                    'eventtype': 'template_card_event',
                    'template_card_event': {
                        'card_type': 'multiple_interaction',
                        'event_key': 'focus_new_submit',
                        'selected_items': {
                            'selected_item': [
                                {'question_key': 'new_project', 'option_ids': {'option_id': ['proj-1']}},
                                {'question_key': 'new_model', 'option_ids': {'option_id': ['antigravity::gemini-4-neon']}},
                                {'question_key': 'new_effort', 'option_ids': {'option_id': ['high']}},
                            ],
                        },
                    },
                },
            }),
            encoding='utf-8',
        )
        with mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown):
            cards.ingest_card_events(self.root)
            focus_chat.process_once(self.root)
        self.assertFalse(bad_file.exists())
        self.assertEqual(len(self.sent_cards), 0)
        with business_queue.db(self.root) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM focus_commands').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM focus_sessions').fetchone()[0], 0)

    def test_install_migrates_legacy_focus_sessions_pending_new_spec(self):
        db_path = self.root / 'legacy_sessions.sqlite3'
        conn = sqlite3.connect(db_path)
        conn.execute("""CREATE TABLE focus_sessions(
            owner_chat TEXT PRIMARY KEY,
            bot_channel TEXT NOT NULL,
            thread_id TEXT,
            thread_title TEXT,
            project_title TEXT,
            pending_new INTEGER NOT NULL DEFAULT 0,
            last_seen_run_id TEXT,
            updated_at REAL NOT NULL
        )""")
        conn.execute(
            "INSERT INTO focus_sessions(owner_chat, bot_channel, pending_new, updated_at) VALUES(?, 'private_bot', 0, 100.0)",
            (self.owner,),
        )
        focus_chat.install(conn)
        focus_chat.install(conn)  # idempotent
        cols = {row[1] for row in conn.execute('PRAGMA table_info(focus_sessions)').fetchall()}
        self.assertIn('pending_new_spec_json', cols)
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT pending_new_spec_json FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
        self.assertIsNone(row['pending_new_spec_json'])
        conn.close()


class FocusChatStreamProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = _setup_owner_root(self.root)
        self.statev2 = self.root / 'statev2.sqlite'
        _create_mock_statev2(self.statev2)
        conn = sqlite3.connect(self.statev2)
        conn.execute("""
            CREATE TABLE orchestration_v2_projection_turn_items (
                id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                run_id TEXT,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        conn.commit()
        conn.close()
        self.sent_cards = []
        self.stream_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _mock_projection(self, _root):
        conn = sqlite3.connect(self.statev2.resolve().as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _mock_send_markdown(self, _root, chatid, text):
        self.sent_cards.append((chatid, text))
        return {'success': True, 'errcode': 0}

    def _mock_send_stream(self, _root, msgid, stream_id, content, *, finish=False, feedback=None, **_kw):
        self.stream_calls.append({
            'msgid': msgid,
            'stream_id': stream_id,
            'content': content,
            'finish': finish,
            'feedback': feedback,
        })
        return {'success': True, 'errcode': 0}

    def _insert_turn_item(self, item_id, tid, rid, ordinal, item_type, status, payload):
        conn = sqlite3.connect(self.statev2)
        conn.execute(
            """INSERT INTO orchestration_v2_projection_turn_items
               (id, thread_id, run_id, ordinal, type, status, payload_json)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (item_id, tid, rid, ordinal, item_type, status, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()

    def test_install_migrates_legacy_focus_turns_columns(self):
        db_path = self.root / 'legacy_focus.sqlite3'
        conn = sqlite3.connect(db_path)
        conn.execute("""CREATE TABLE focus_turns(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_chat TEXT NOT NULL,
            bot_channel TEXT NOT NULL,
            thread_id TEXT,
            thread_title TEXT,
            msgid TEXT UNIQUE,
            prompt TEXT,
            kind TEXT NOT NULL,
            start_spec_json TEXT,
            state TEXT NOT NULL DEFAULT 'queued',
            prev_run_id TEXT,
            prev_run_count INTEGER NOT NULL DEFAULT 0,
            target_run_id TEXT,
            settled_sig TEXT,
            settled_since REAL,
            last_progress_at REAL,
            reply_text TEXT,
            created_at REAL NOT NULL,
            sent_at REAL,
            finished_at REAL,
            error TEXT
        )""")
        conn.execute(
            """INSERT INTO focus_turns(owner_chat, bot_channel, thread_id, msgid, prompt, kind, state, created_at)
               VALUES(?, 'private_bot', 'tid-1', 'm-legacy-1', 'hi', 'send', 'waiting', 100.0)""",
            (self.owner,),
        )
        focus_chat.install(conn)
        focus_chat.install(conn)  # idempotent
        cols = {row[1] for row in conn.execute('PRAGMA table_info(focus_turns)').fetchall()}
        for expected_col in (
            'stream_id', 'stream_started_at', 'stream_last_push_at', 'stream_last_sig', 'stream_closed'
        ):
            self.assertIn(expected_col, cols)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM focus_turns WHERE msgid='m-legacy-1'").fetchone()
        self.assertIsNone(row['stream_id'])
        self.assertEqual(row['stream_closed'], 0)
        conn.close()

    def test_read_live_run_progress_and_format_live_progress(self):
        self.assertEqual(focus_chat.read_live_run_progress(self.root, 'tid-running-001', ''), {})
        with mock.patch.object(t3_client, '_projection', side_effect=OSError('no db')):
            self.assertEqual(focus_chat.read_live_run_progress(self.root, 'tid-running-001', 'run-r2'), {})

        tid = 'tid-running-001'
        rid = 'run-r2'
        self._insert_turn_item('it-1', tid, rid, 1, 'user_message', 'completed', {'text': '排查'})
        self._insert_turn_item('it-2', tid, rid, 2, 'todo_list', 'running', {
            'steps': [
                {'text': '读取配置', 'status': 'completed'},
                {'text': '修改逻辑', 'status': 'in_progress'},
                {'text': '跑单测', 'status': 'pending'},
                {'text': '异常步骤', 'status': 'failed'},
            ],
        })
        self._insert_turn_item('it-3', tid, rid, 3, 'dynamic_tool', 'completed', {
            'toolName': 'Read',
            'title': 'Read /C:/repo/bridge/focus_chat.py',
            'input': {'Path': '/C:/repo/bridge/focus_chat.py'},
        })
        self._insert_turn_item('it-4', tid, rid, 4, 'file_change', 'completed', {
            'fileName': '/C:/repo/bridge/focus_chat.py',
        })
        self._insert_turn_item('it-5', tid, rid, 5, 'file_change', 'completed', {
            'fileName': r'C:\repo\tests\test_focus_chat.py',
        })
        self._insert_turn_item('it-6', tid, rid, 6, 'file_change', 'completed', {
            'fileName': '/C:/repo/bridge/focus_chat.py',  # duplicate basename
        })
        self._insert_turn_item('it-7', tid, rid, 7, 'command_execution', 'running', {'input': 'python -m unittest'})
        self._insert_turn_item('it-8', tid, rid, 8, 'subagent', 'running', {'title': 'Live Progress Reviewer'})
        self._insert_turn_item('it-9', tid, rid, 9, 'assistant_message', 'running', {
            'text': "[T3 Code: tool msg]\n正在汇总检查结果。\n<<<FEIYU_JSON>>>\n{}\n<<<END_FEIYU_JSON>>>",
        })

        with mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection):
            prog = focus_chat.read_live_run_progress(self.root, tid, rid)

        self.assertEqual(len(prog['todo_steps']), 4)
        self.assertEqual(prog['active_subagents'], ['Live Progress Reviewer'])
        self.assertEqual(prog['changed_files'], ['focus_chat.py', 'test_focus_chat.py'])
        self.assertEqual(prog['tool_count'], 6)  # dynamic_tool + 3 file_change + command_execution + subagent
        self.assertEqual(prog['latest_activity'], '🤖 子代理执行中：Live Progress Reviewer')
        self.assertIn('正在汇总检查结果。', prog['streaming_text'])

        text_5s, sig_5s = focus_chat.format_live_progress('排查登录超时', 5.0, prog)
        text_72s, sig_72s = focus_chat.format_live_progress('排查登录超时', 72.0, prog)
        self.assertIn('⏳ **「排查登录超时」处理中**（5秒）', text_5s)
        self.assertIn('⏳ **「排查登录超时」处理中**（1分12秒）', text_72s)
        self.assertIn('🤖 子代理执行中：Live Progress Reviewer · 已执行 6 步 · 已改 2 个文件（focus_chat.py, test_focus_chat.py）', text_5s)
        self.assertIn('✅ 读取配置', text_5s)
        self.assertIn('🔄 修改逻辑', text_5s)
        self.assertIn('⬜ 跑单测', text_5s)
        self.assertIn('❌ 异常步骤', text_5s)
        self.assertIn('正在汇总检查结果。', text_5s)
        self.assertNotIn('[T3 Code:', text_5s)
        self.assertNotIn('FEIYU_JSON', text_5s)
        self.assertNotEqual(sig_5s, sig_72s)  # 5s (bucket 0) vs 72s (bucket 4)

        # Length bound <= 3000 even with oversized streaming_text
        huge_prog = dict(prog, streaming_text='甲' * 5000)
        huge_text, _ = focus_chat.format_live_progress('排查登录超时', 5.0, huge_prog)
        self.assertLessEqual(len(huge_text), 3000)

    def test_same_run_steer_keeps_latest_stream_and_scopes_progress_and_requests(self):
        tid, rid = 'tid-running-001', 'run-r1'
        clock = [1200.0]
        info = {'thread': dict(threadId=tid, title='排查', status='running', latestRunId=rid,
                               activeRunId=rid, runCount=1, pendingRequestCount=2),
                'messages': [{'role': 'assistant', 'runId': rid, 'text': '过时的回复'}]}
        with closing(sqlite3.connect(self.statev2)) as conn:
            conn.execute('CREATE TABLE orchestration_v2_projection_messages '
                         '(thread_id TEXT, run_id TEXT, message_id TEXT, role TEXT)')
            for mid in ('p1', 'p2'):
                conn.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,'user')",
                             (tid, rid, mid))
            conn.commit()
        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(c, self.owner, 'private_bot', tid, '排查', 'Example', rid, 1190.0)

        def queue(mid):
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, mid, '继续')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, mid, '继续'), item, clock[0])

        def add(i, kind, state='completed', **payload):
            self._insert_turn_item(str(i), tid, rid, i, kind, state, payload)

        def tick(seconds=3.1):
            clock[0] += seconds
            return focus_chat.process_once(self.root)

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', return_value=info),
            mock.patch.object(t3_client, 'send_message', side_effect=[
                dict(exit_code=0, run_id=rid, message_id=m, status='steered') for m in ('p1', 'p2')]),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=self._mock_send_stream),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: clock[0]),
        ):
            add(1, 'user_message', messageId='p1')
            add(2, 'assistant_message', text='旧进度', phase='commentary')
            add(3, 'user_input_request', 'waiting', requestId='old', questions=[dict(question='旧问题')])
            queue('w1')
            self.assertTrue(tick())
            self.assertIn('旧问题', self.sent_cards[-1][1])
            self.sent_cards.clear()
            queue('w2')
            self.assertTrue(tick())
            self.assertTrue(tick())
            self.assertNotIn('旧进度', self.stream_calls[-1]['content'])
            add(4, 'user_message', messageId='p2')
            self.assertTrue(tick())
            self.assertFalse(self.sent_cards)
            self.assertNotIn('旧进度', self.stream_calls[-1]['content'])
            add(5, 'assistant_message', text='正在查新消息', phase='commentary')
            self.assertTrue(tick())
            self.assertIn('正在查新消息', self.stream_calls[-1]['content'])
            self.assertFalse(self.stream_calls[-1]['finish'])
            focus_chat._handle_exit_command(self.root, dict(owner_chat=self.owner))
            with mock.patch.object(focus_chat, '_resolve_switch_target', return_value=(tid, '排查', 'Example', None)):
                focus_chat._handle_switch_command(
                    self.root, dict(owner_chat=self.owner, bot_channel='private_bot', arg='1'))
            self.assertIn('正在查新消息', self.sent_cards[-1][1])
            with business_queue.db(self.root) as c:
                self.assertEqual(c.execute("SELECT count(*) FROM focus_turns WHERE state='waiting'").fetchone()[0], 1)
            focus_chat._handle_who_command(self.root, {'owner_chat': self.owner})
            self.assertIn('运行中', self.sent_cards[-1][1])
            self.assertIn('正在查新消息', self.sent_cards[-1][1])
            self.sent_cards.clear()
            add(6, 'user_input_request', 'waiting', requestId='new',
                questions=[dict(question='新问题', options=[dict(label='选项甲')])])
            self.assertTrue(tick())
            self.assertTrue(tick())
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('新问题（选项甲）', self.sent_cards[0][1])
            self.assertNotIn('旧问题', self.sent_cards[0][1])
            add(7, 'assistant_message', text='最终结论', phase='final_answer')
            info['thread'].update(status='completed', activeRunId=None)
            with mock.patch.object(t3_client, '_projection', side_effect=sqlite3.OperationalError('busy')):
                self.assertTrue(tick())
                self.assertTrue(tick())
                self.assertFalse(self.stream_calls[-1]['finish'])
            self.assertTrue(tick())
            self.assertFalse(tick())
            ends = [(s['msgid'], s['content']) for s in self.stream_calls if s['finish']]
            self.assertEqual([m for m, _ in ends], ['w1', 'w2'])
            self.assertIn('合并', ends[0][1])
            self.assertIn('最终结论', ends[1][1])
            with business_queue.db(self.root) as c:
                rows = c.execute('SELECT state, reply_text FROM focus_turns ORDER BY id').fetchall()
                self.assertEqual([tuple(r) for r in rows], [('merged', None), ('delivered', '最终结论')])

    def test_happy_path_single_bubble_streaming(self):
        threads_state = {
            'tid-running-001': {
                'thread': {
                    'threadId': 'tid-running-001',
                    'projectId': 'proj-1',
                    'title': '排查登录超时',
                    'status': 'completed',
                    'latestRunId': 'run-r1',
                    'activeRunId': None,
                    'runCount': 1,
                    'pendingRequestCount': 2,
                    'pendingBackgroundTasks': [],
                    'blockedOnThreadWait': False,
                },
                'messages': [
                    {'role': 'assistant', 'runId': 'run-r1', 'text': '上一轮完成。'},
                ],
                'error': None,
            },
        }
        fake_clock = [1000.0]

        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(
                c, self.owner, 'private_bot', 'tid-running-001', '排查登录超时', 'ExampleProject', 'run-r1', 990.0,
            )

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=lambda _r, tid, **kw: json.loads(json.dumps(threads_state[tid]))),
            mock.patch.object(t3_client, 'send_message', return_value={'exit_code': 0, 'thread_id': 'tid-running-001', 'run_id': 'run-r2'}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=self._mock_send_stream),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]),
        ):
            # 1. Send plain message -> opens stream bubble (finish=False), ZERO send_markdown ack
            with business_queue.db(self.root, True) as c:
                it = _make_item(self.owner, 'm-stream-happy', '继续排查 504')
                business_queue.insert_source(c, it)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-stream-happy', '继续排查 504'), it, 1000.0)
            self.assertTrue(focus_chat.process_once(self.root))
            self.assertEqual(len(self.sent_cards), 0)
            self.assertEqual(len(self.stream_calls), 1)
            open_call = self.stream_calls[0]
            self.assertEqual(open_call['msgid'], 'm-stream-happy')
            self.assertFalse(open_call['finish'])
            self.assertEqual(open_call['feedback'], {'id': open_call['stream_id']})
            self.assertIn('排查登录超时', open_call['content'])
            stream_id = open_call['stream_id']

            # Running run-r2 in T3
            threads_state['tid-running-001']['thread'].update({
                'status': 'running',
                'latestRunId': 'run-r2',
                'activeRunId': 'run-r2',
                'runCount': 2,
            })
            self._insert_turn_item('it-s1', 'tid-running-001', 'run-r2', 1, 'todo_list', 'running', {
                'steps': [{'text': '检查网关日志', 'status': 'running'}],
            })
            self._insert_turn_item('it-s2', 'tid-running-001', 'run-r2', 2, 'command_execution', 'running', {'input': 'grep 504'})

            # 2. Within 3s throttle -> no push
            fake_clock[0] = 1001.5
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 1)

            # 3. Past 3s -> pushes live progress on same stream_id
            fake_clock[0] = 1003.5
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 2)
            self.assertEqual(self.stream_calls[1]['stream_id'], stream_id)
            self.assertFalse(self.stream_calls[1]['finish'])
            self.assertIn('⚙️ 正在执行命令', self.stream_calls[1]['content'])
            self.assertIn('🔄 检查网关日志', self.stream_calls[1]['content'])

            # 4. Past 3s again, same progress & same 15s bucket -> no redundant push
            fake_clock[0] = 1007.0
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 2)

            # 5. Cross 15s bucket -> heartbeat push
            fake_clock[0] = 1016.0
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 3)
            self.assertIn('16秒', self.stream_calls[2]['content'])

            # 6. Complete run-r2 + 2s settle debounce -> closes SAME stream_id with finish=True
            threads_state['tid-running-001']['thread'].update({
                'status': 'completed',
                'activeRunId': None,
            })
            threads_state['tid-running-001']['messages'].append(
                {'role': 'assistant', 'runId': 'run-r2', 'text': '已修复网关超时配置。'}
            )
            fake_clock[0] = 1020.0
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 3)  # debouncing
            fake_clock[0] = 1022.5
            self.assertFalse(focus_chat.process_once(self.root))
            self.assertEqual(len(self.stream_calls), 4)
            final_call = self.stream_calls[3]
            self.assertEqual(final_call['stream_id'], stream_id)
            self.assertTrue(final_call['finish'])
            self.assertIn('🤖 **「排查登录超时」**', final_call['content'])
            self.assertIn('已修复网关超时配置。', final_call['content'])
            self.assertEqual(len(self.sent_cards), 0)

        with business_queue.db(self.root) as c:
            row = c.execute("SELECT state, stream_closed FROM focus_turns WHERE msgid='m-stream-happy'").fetchone()
        self.assertEqual(row['state'], 'delivered')
        self.assertEqual(row['stream_closed'], 1)

    def test_stream_nine_minute_handoff_and_active_delivery(self):
        threads_state = {
            'tid-running-001': {
                'thread': {
                    'threadId': 'tid-running-001',
                    'projectId': 'proj-1',
                    'title': '排查登录超时',
                    'status': 'completed',
                    'latestRunId': 'run-r1',
                    'activeRunId': None,
                    'runCount': 1,
                    'pendingRequestCount': 0,
                    'pendingBackgroundTasks': [],
                    'blockedOnThreadWait': False,
                },
                'messages': [],
                'error': None,
            },
        }
        fake_clock = [1000.0]

        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(
                c, self.owner, 'private_bot', 'tid-running-001', '排查登录超时', 'ExampleProject', 'run-r1', 990.0,
            )

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=lambda _r, tid, **kw: json.loads(json.dumps(threads_state[tid]))),
            mock.patch.object(t3_client, 'send_message', return_value={'exit_code': 0, 'thread_id': 'tid-running-001', 'run_id': 'run-r2'}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=self._mock_send_stream),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]),
        ):
            with business_queue.db(self.root, True) as c:
                it = _make_item(self.owner, 'm-stream-9min', '运行超长分析')
                business_queue.insert_source(c, it)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-stream-9min', '运行超长分析'), it, 1000.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 1)
            stream_id = self.stream_calls[0]['stream_id']

            threads_state['tid-running-001']['thread'].update({
                'status': 'running',
                'latestRunId': 'run-r2',
                'activeRunId': 'run-r2',
                'runCount': 2,
            })

            # Exceed 9 minutes (540s) -> closes stream with handoff message
            fake_clock[0] = 1541.0
            self.assertTrue(focus_chat.process_once(self.root))
            self.assertEqual(len(self.stream_calls), 2)
            handoff_call = self.stream_calls[1]
            self.assertEqual(handoff_call['stream_id'], stream_id)
            self.assertTrue(handoff_call['finish'])
            self.assertIn('已运行超 9 分钟', handoff_call['content'])
            self.assertIn('仍在后台继续执行', handoff_call['content'])

            with business_queue.db(self.root) as c:
                row = c.execute("SELECT stream_closed FROM focus_turns WHERE msgid='m-stream-9min'").fetchone()
            self.assertEqual(row['stream_closed'], 1)

            # Thread completes later -> delivers final reply via send_markdown_chunked, NOT send_stream
            threads_state['tid-running-001']['thread'].update({
                'status': 'completed',
                'activeRunId': None,
            })
            threads_state['tid-running-001']['messages'].append(
                {'role': 'assistant', 'runId': 'run-r2', 'text': '长任务最终结果已完成。'}
            )
            fake_clock[0] = 1600.0
            focus_chat.process_once(self.root)
            fake_clock[0] = 1602.5
            self.assertFalse(focus_chat.process_once(self.root))
            self.assertEqual(len(self.stream_calls), 2)  # no more stream calls
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('长任务最终结果已完成。', self.sent_cards[0][1])

    def test_stream_failure_fallback_to_active_markdown(self):
        threads_state = {
            'tid-running-001': {
                'thread': {
                    'threadId': 'tid-running-001',
                    'projectId': 'proj-1',
                    'title': '排查登录超时',
                    'status': 'completed',
                    'latestRunId': 'run-r1',
                    'activeRunId': None,
                    'runCount': 1,
                    'pendingRequestCount': 0,
                    'pendingBackgroundTasks': [],
                    'blockedOnThreadWait': False,
                },
                'messages': [],
                'error': None,
            },
        }
        fake_clock = [2000.0]

        def flaky_or_expired_stream(_root, msgid, stream_id, content, *, finish=False, feedback=None, **_kw):
            self.stream_calls.append({'msgid': msgid, 'stream_id': stream_id, 'content': content, 'finish': finish})
            if finish:
                return {'success': False, 'errcode': -6, 'errmsg': 'stream_frame_not_found'}
            return {'success': True, 'errcode': 0}

        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(
                c, self.owner, 'private_bot', 'tid-running-001', '排查登录超时', 'ExampleProject', 'run-r1', 1990.0,
            )

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=lambda _r, tid, **kw: json.loads(json.dumps(threads_state[tid]))),
            mock.patch.object(t3_client, 'send_message', return_value={'exit_code': 0, 'thread_id': 'tid-running-001', 'run_id': 'run-r2'}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=flaky_or_expired_stream),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]),
            mock.patch.object(focus_chat.time, 'sleep') as mock_sleep,
        ):
            with business_queue.db(self.root, True) as c:
                it = _make_item(self.owner, 'm-stream-fail', '检查崩溃')
                business_queue.insert_source(c, it)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-stream-fail', '检查崩溃'), it, 2000.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 1)

            threads_state['tid-running-001']['thread'].update({
                'status': 'completed',
                'latestRunId': 'run-r2',
                'activeRunId': None,
                'runCount': 2,
            })
            threads_state['tid-running-001']['messages'].append(
                {'role': 'assistant', 'runId': 'run-r2', 'text': '兜底推送的完整结果。'}
            )
            fake_clock[0] = 2005.0
            focus_chat.process_once(self.root)
            fake_clock[0] = 2007.5
            self.assertFalse(focus_chat.process_once(self.root))

            # -6 must NOT retry, and must immediately fall back to send_markdown_chunked
            self.assertEqual(len(self.stream_calls), 2)
            mock_sleep.assert_not_called()
            self.assertEqual(len(self.sent_cards), 1)
            self.assertIn('兜底推送的完整结果。', self.sent_cards[0][1])

        with business_queue.db(self.root) as c:
            row = c.execute("SELECT state, stream_closed FROM focus_turns WHERE msgid='m-stream-fail'").fetchone()
        self.assertEqual(row['state'], 'delivered')
        self.assertEqual(row['stream_closed'], 1)

    def test_multi_chunk_final_reply_closes_stream_and_sends_remaining(self):
        long_reply = '\n\n'.join(f'第{i}段：' + ('超长内容测试' * 200) for i in range(15))
        self.assertGreater(len(long_reply.encode('utf-8')), 25000)
        threads_state = {
            'tid-running-001': {
                'thread': {
                    'threadId': 'tid-running-001',
                    'projectId': 'proj-1',
                    'title': '排查登录超时',
                    'status': 'completed',
                    'latestRunId': 'run-r1',
                    'activeRunId': None,
                    'runCount': 1,
                    'pendingRequestCount': 0,
                    'pendingBackgroundTasks': [],
                    'blockedOnThreadWait': False,
                },
                'messages': [],
                'error': None,
            },
        }
        fake_clock = [3000.0]

        with business_queue.db(self.root, True) as c:
            focus_chat.install(c)
            focus_chat._upsert_focus_session(
                c, self.owner, 'private_bot', 'tid-running-001', '排查登录超时', 'ExampleProject', 'run-r1', 2990.0,
            )

        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'show_thread', side_effect=lambda _r, tid, **kw: json.loads(json.dumps(threads_state[tid]))),
            mock.patch.object(t3_client, 'send_message', return_value={'exit_code': 0, 'thread_id': 'tid-running-001', 'run_id': 'run-r2'}),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=self._mock_send_stream),
            mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]),
        ):
            with business_queue.db(self.root, True) as c:
                it = _make_item(self.owner, 'm-stream-chunk', '输出长报告')
                business_queue.insert_source(c, it)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-stream-chunk', '输出长报告'), it, 3000.0)
            focus_chat.process_once(self.root)
            self.assertEqual(len(self.stream_calls), 1)
            stream_id = self.stream_calls[0]['stream_id']

            threads_state['tid-running-001']['thread'].update({
                'status': 'completed',
                'latestRunId': 'run-r2',
                'activeRunId': None,
                'runCount': 2,
            })
            threads_state['tid-running-001']['messages'].append(
                {'role': 'assistant', 'runId': 'run-r2', 'text': long_reply}
            )
            fake_clock[0] = 3005.0
            focus_chat.process_once(self.root)
            fake_clock[0] = 3007.5
            self.assertFalse(focus_chat.process_once(self.root))

            self.assertEqual(len(self.stream_calls), 2)
            chunk1_call = self.stream_calls[1]
            self.assertEqual(chunk1_call['stream_id'], stream_id)
            self.assertTrue(chunk1_call['finish'])
            self.assertIn('（第 1/', chunk1_call['content'])
            self.assertGreaterEqual(len(self.sent_cards), 1)
            self.assertIn('（第 2/', self.sent_cards[0][1])

        with business_queue.db(self.root) as c:
            row = c.execute("SELECT state, stream_closed FROM focus_turns WHERE msgid='m-stream-chunk'").fetchone()
        self.assertEqual(row['state'], 'delivered')
        self.assertEqual(row['stream_closed'], 1)


if __name__ == '__main__':
    unittest.main()
