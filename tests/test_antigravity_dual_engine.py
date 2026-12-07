"""Unit and integration tests for Antigravity Desktop Sidecar + T3 dual-engine support."""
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

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import antigravity_client
import business_queue
import engine_router
import focus_chat
import private_bot_control
import bridge_updater
import t3_client


def _setup_owner_root(tmpdir: Path) -> str:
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
            'antigravity_enabled': True,
            'antigravity_home': str(tmpdir / 'agy_home'),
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


def _make_item(owner, msgid, text=''):
    return {
        'msgid': msgid,
        'chatid': owner,
        'sender': owner,
        'received_at': '2026-12-07T10:00:00Z',
        'chattype': 'single',
        'msgtype': 'text',
        'direct': text,
        'bot_channel': 'private_bot',
        'quotes': [],
        'attachments': [],
    }


def _make_row(owner, msgid, text=''):
    return {
        'msgid': msgid,
        'chatid': owner,
        'sender': owner,
        'received_at': '2026-12-07T10:00:00Z',
        'chattype': 'single',
        'msgtype': 'text',
        'parts': [{'type': 'text', 'quoted': False, 'text': text}],
        'attachments': [],
        'bot_channel': 'private_bot',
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
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, updated_at, payload_json) VALUES(?,?,?,?,?)",
        ('tid-t3-001', 'proj-1', 'T3 测试任务', '2026-12-07T09:00:00Z', '{}'),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, status, requested_at, completed_at) VALUES(?,?,?,?,?,?)",
        ('run-t3-1', 'tid-t3-001', 1, 'completed', '2026-12-07T08:55:00Z', '2026-12-07T09:00:00Z'),
    )
    conn.commit()
    conn.close()


class _FakeSidecarState:
    def __init__(self, app_data_dir: Path, token: str):
        self.app_data_dir = app_data_dir
        self.token = token
        self.has_ls = True
        self.projects = [
            {'project_id': 'agy-proj-1', 'title': 'DesktopProj', 'workspace_root': r'C:\Users\YOUR_USER\proj'},
        ]
        self.conversations = {
            'conv-111': {
                'id': 'conv-111',
                'annotations': {'title': '桌面端分析任务'},
                'metadata': {'projectId': 'agy-proj-1', 'createTime': '2026-12-07T10:00:00Z'},
                'state': {'runState': 'RUN_STATE_IDLE', 'updateTime': '2026-12-07T10:05:00Z'},
                'projectTitle': 'DesktopProj',
            }
        }
        self.calls = []


def _start_fake_sidecar(state: _FakeSidecarState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code, data):
            body = json.dumps(data).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get('Authorization') != f'Bearer {state.token}':
                return self._send(401, {'ok': False, 'error': f"Unauthorized auth={self.headers.get('Authorization')}"})
            if self.path == '/health':
                return self._send(200, {
                    'ok': True,
                    'pid': os.getpid(),
                    'app_data_dir': str(state.app_data_dir),
                    'has_ls': state.has_ls,
                    'has_agentapi': True,
                })
            return self._send(404, {'ok': False, 'error': 'Not Found'})

        def do_POST(self):
            if self.headers.get('Authorization') != f'Bearer {state.token}':
                return self._send(401, {'ok': False, 'error': 'Unauthorized'})
            length = int(self.headers.get('Content-Length') or '0')
            raw = self.rfile.read(length).decode('utf-8') if length > 0 else '{}'
            body = json.loads(raw or '{}')
            state.calls.append((self.path, body))
            if self.path == '/api/list_projects':
                return self._send(200, {'ok': True, 'projects': state.projects})
            if self.path == '/api/list_conversations':
                return self._send(200, {'ok': True, 'conversations': list(state.conversations.values())})
            if self.path == '/api/get_conversation':
                cid = body.get('conversationId')
                conv = state.conversations.get(cid)
                if not conv:
                    return self._send(404, {'ok': False, 'error': 'not found'})
                return self._send(200, {'ok': True, 'conversation': conv})
            if self.path == '/api/create_conversation':
                new_id = f'conv-new-{len(state.calls)}'
                conv = {
                    'id': new_id,
                    'annotations': {'title': body.get('title') or '新会话'},
                    'metadata': {'projectId': body.get('projectId') or 'agy-proj-1', 'createTime': '2026-12-07T10:10:00Z'},
                    'state': {'runState': 'RUN_STATE_RUNNING', 'updateTime': '2026-12-07T10:10:00Z'},
                    'projectTitle': 'DesktopProj',
                }
                state.conversations[new_id] = conv
                return self._send(200, {'ok': True, 'conversation': conv})
            if self.path == '/api/send_as_user':
                cid = body.get('conversationId')
                if cid in state.conversations:
                    state.conversations[cid]['state']['runState'] = 'RUN_STATE_RUNNING'
                return self._send(200, {'ok': True, 'result': {'queued': True}})
            return self._send(404, {'ok': False, 'error': 'Not Found'})

    srv = HTTPServer(('127.0.0.1', 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


class AntigravityClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = _setup_owner_root(self.root)
        self.agy_home = self.root / 'agy_home'
        self.agy_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_id_helpers_and_endpoint_validation(self):
        self.assertTrue(antigravity_client.is_agy_thread_id('agy:abc'))
        self.assertFalse(antigravity_client.is_agy_thread_id('agy:'))
        self.assertFalse(antigravity_client.is_agy_thread_id('tid-123'))
        self.assertEqual(antigravity_client.make_agy_thread_id('abc'), 'agy:abc')
        self.assertEqual(antigravity_client.make_agy_thread_id('agy:abc'), 'agy:abc')
        self.assertEqual(antigravity_client.strip_agy_thread_id('agy:abc'), 'abc')

        self.assertTrue(antigravity_client.is_agy_project_id('agy::p1'))
        self.assertFalse(antigravity_client.is_agy_project_id('agy:p1'))
        self.assertEqual(antigravity_client.make_agy_project_id('p1'), 'agy::p1')
        self.assertEqual(antigravity_client.strip_agy_project_id('agy::p1'), 'p1')

        ep_path = antigravity_client.endpoint_file(self.root)
        ep_path.parent.mkdir(parents=True, exist_ok=True)
        # Invalid host rejected
        ep_path.write_text(json.dumps({'host': '0.0.0.0', 'port': 12345, 'token': 'tok'}), encoding='utf-8')
        self.assertIsNone(antigravity_client.load_endpoint(self.root))
        # Invalid port rejected
        ep_path.write_text(json.dumps({'host': '127.0.0.1', 'port': 99999, 'token': 'tok'}), encoding='utf-8')
        self.assertIsNone(antigravity_client.load_endpoint(self.root))
        # Valid endpoint accepted
        ep_path.write_text(json.dumps({'host': '127.0.0.1', 'port': 12345, 'token': 'secret-tok'}), encoding='utf-8')
        self.assertEqual(antigravity_client.load_endpoint(self.root)['port'], 12345)

    def test_transcript_path_safety_and_parser(self):
        self.assertIsNone(antigravity_client._transcript_path(self.agy_home, '../escape'))
        self.assertIsNone(antigravity_client._transcript_path(self.agy_home, 'a/b'))
        valid = antigravity_client._transcript_path(self.agy_home, 'conv-111')
        self.assertIsNotNone(valid)
        valid.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            json.dumps({
                'step_index': 0,
                'source': 'USER_EXPLICIT',
                'type': 'USER_INPUT',
                'status': 'DONE',
                'content': '<runtime_info>x</runtime_info>\n<USER_REQUEST>\n先帮我看下配置\n</USER_REQUEST>\n<ADDITIONAL_METADATA>y</ADDITIONAL_METADATA>',
            }),
            json.dumps({
                'step_index': 1,
                'source': 'MODEL',
                'type': 'PLANNER_RESPONSE',
                'status': 'DONE',
                'content': '第一轮已完成。',
            }),
            json.dumps({
                'step_index': 2,
                'source': 'USER_EXPLICIT',
                'type': 'USER_INPUT',
                'status': 'DONE',
                'content': '<user_request>修改 foo.py 并运行单测</user_request>',
            }),
            json.dumps({
                'step_index': 3,
                'source': 'MODEL',
                'type': 'PLANNER_RESPONSE',
                'status': 'DONE',
                'thinking': '**Inspecting foo.py**\nChecking code.',
                'tool_calls': [
                    {'name': 'update_steps', 'args': {'steps': json.dumps([
                        {'title': 'Read config', 'status': 'done'},
                        {'title': 'Patch foo.py', 'status': 'in_progress'},
                    ])}},
                    {'name': 'edit_file', 'args': {'Path': json.dumps(r'C:\Users\YOUR_USER\repo\foo.py')}},
                    {'name': 'invoke_subagent', 'args': {'Role': '"Code Reviewer"'}},
                ],
                'content': '正在整理最终改动...',
            }),
            json.dumps({
                'step_index': 4,
                'source': 'MODEL',
                'type': 'ERROR_MESSAGE',
                'status': 'ERROR',
                'content': '工具执行失败',
            }),
            '{"torn_last_line": ',
        ]
        valid.write_text('\n'.join(lines), encoding='utf-8')
        parsed = antigravity_client.parse_transcript(valid)
        self.assertEqual(parsed['turn_count'], 2)
        self.assertEqual(parsed['latest_run_id'], 'agy_step_2')
        self.assertEqual(parsed['last_error'], '工具执行失败')
        self.assertEqual(
            [(m['role'], m['text'], m['runId']) for m in parsed['messages']],
            [
                ('user', '先帮我看下配置', 'agy_step_0'),
                ('assistant', '第一轮已完成。', 'agy_step_0'),
                ('user', '修改 foo.py 并运行单测', 'agy_step_2'),
                ('assistant', '正在整理最终改动...', 'agy_step_2'),
            ],
        )
        prog = parsed['progress']
        self.assertEqual(prog['tool_count'], 3)
        self.assertEqual(prog['changed_files'], ['foo.py'])
        self.assertEqual(prog['todo_steps'], [
            {'text': 'Read config', 'status': 'done'},
            {'text': 'Patch foo.py', 'status': 'in_progress'},
        ])
        self.assertEqual(prog['active_subagents'], ['Code Reviewer'])
        self.assertEqual(prog['latest_activity'], '🤖 委派子代理 Code Reviewer')
        self.assertEqual(prog['streaming_text'], '正在整理最终改动...')

    def test_sidecar_http_wrappers_and_token_redaction(self):
        secret = 'super-secret-token-xyz'
        state = _FakeSidecarState(self.agy_home, secret)
        srv = _start_fake_sidecar(state)
        try:
            ep_path = antigravity_client.endpoint_file(self.root)
            ep_path.parent.mkdir(parents=True, exist_ok=True)
            ep_path.write_text(json.dumps({
                'host': '127.0.0.1',
                'port': srv.server_port,
                'token': secret,
                'app_data_dir': str(self.agy_home),
            }), encoding='utf-8')

            self.assertEqual(antigravity_client.server_status(self.root), (True, 'ok'))
            state.has_ls = False
            self.assertEqual(antigravity_client.server_status(self.root), (False, 'ls_unavailable'))
            state.has_ls = True

            projs = antigravity_client.list_active_projects(self.root)
            self.assertEqual(len(projs), 1)
            self.assertEqual(projs[0]['project_id'], 'agy::agy-proj-1')
            self.assertEqual(projs[0]['engine'], 'agy')

            threads = antigravity_client.list_recent_threads(self.root)
            self.assertEqual(len(threads), 1)
            self.assertEqual(threads[0]['thread_id'], 'agy:conv-111')
            self.assertEqual(threads[0]['status'], 'idle')

            # Token must never leak in error message
            state.conversations.clear()
            try:
                antigravity_client._request(self.root, 'GET', '/nonexistent-route')
                self.fail('expected RuntimeError')
            except RuntimeError as exc:
                self.assertNotIn(secret, str(exc))

            # Even if server echoes the endpoint token in an HTTP 401/500 body, it is redacted
            ep_path.write_text(json.dumps({
                'host': '127.0.0.1',
                'port': srv.server_port,
                'token': secret,
            }), encoding='utf-8')
            state.token = 'different-expected-token'
            ok, reason = antigravity_client.server_status(self.root)
            self.assertFalse(ok)
            self.assertNotIn(secret, reason)
        finally:
            srv.shutdown()
            srv.server_close()


class DualEngineRouterAndFocusChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = _setup_owner_root(self.root)
        self.agy_home = self.root / 'agy_home'
        self.agy_home.mkdir(parents=True, exist_ok=True)
        self.statev2 = self.root / 'statev2.sqlite'
        _create_mock_statev2(self.statev2)
        self.sidecar_state = _FakeSidecarState(self.agy_home, 'tok-dual-123')
        self.srv = _start_fake_sidecar(self.sidecar_state)
        ep_path = antigravity_client.endpoint_file(self.root)
        ep_path.parent.mkdir(parents=True, exist_ok=True)
        ep_path.write_text(json.dumps({
            'host': '127.0.0.1',
            'port': self.srv.server_port,
            'token': 'tok-dual-123',
            'app_data_dir': str(self.agy_home),
        }), encoding='utf-8')
        self.sent_cards = []
        self.sent_template_cards = []
        self.stream_calls = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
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

    def _mock_send_stream(self, _root, msgid, stream_id, content, *, finish=False, feedback=None, **_kw):
        self.stream_calls.append({'msgid': msgid, 'stream_id': stream_id, 'content': content, 'finish': finish})
        return {'success': True, 'errcode': 0}

    def test_parse_dual_engine_commands(self):
        cases = [
            ('/ls agy', ('list', 'agy:12')),
            ('/ls agy 15', ('list', 'agy:15')),
            ('【对话 agy】', ('list', 'agy:12')),
            ('/ls t3 10', ('list', 't3:10')),
            ('【对话 t3】', ('list', 't3:12')),
            ('/new agy', ('new', 'agy')),
            ('【新对话 agy】', ('new', 'agy')),
            ('/new t3', ('new', 't3')),
            ('【新对话 t3】', ('new', 't3')),
            ('/new agy 帮我排查下', ('new', 'agy 帮我排查下')),
            ('【新对话 agy】帮我排查下', ('new', 'agy 帮我排查下')),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(focus_chat.parse_command(text), expected)

    def test_merged_list_and_engine_filter(self):
        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(private_bot_control, 'send_template_card', side_effect=self._mock_send_template_card),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item = _make_item(self.owner, 'm-ls-all', '/ls')
                business_queue.insert_source(c, item)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-ls-all', '/ls'), item, 100.0)
            focus_chat.process_once(self.root)

        self.assertEqual(len(self.sent_template_cards), 1)
        opts = self.sent_template_cards[0][1]['checkbox']['option_list']
        self.assertRegex(opts[0]['id'], r'^listing_[0-9]+_1$')
        self.assertEqual(opts[1]['id'], 'tid-t3-001')
        self.assertIn('[AGY]', opts[0]['text'])
        self.assertIn('[T3]', opts[1]['text'])

        # /ls agy when sidecar offline sends clear notice
        self.sent_cards.clear()
        self.sent_template_cards.clear()
        antigravity_client.endpoint_file(self.root).unlink()
        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
        ):
            with business_queue.db(self.root, True) as c:
                item2 = _make_item(self.owner, 'm-ls-agy-off', '/ls agy')
                business_queue.insert_source(c, item2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-ls-agy-off', '/ls agy'), item2, 101.0)
            focus_chat.process_once(self.root)
        self.assertEqual(len(self.sent_cards), 1)
        self.assertIn('Sidecar 当前未在线', self.sent_cards[0][1])

    def test_dual_new_cards_smart_config_and_agy_turn_lifecycle(self):
        catalog = {
            'providers': {'antigravity': {'id': 'antigravity'}},
            'models': [{'provider': 'antigravity', 'id': 'gemini-4-neon', 'option_id': 'thought_level', 'efforts': ['high']}],
        }
        with (
            mock.patch.object(t3_client, '_projection', side_effect=self._mock_projection),
            mock.patch.object(t3_client, 'live_catalog', return_value=catalog),
            mock.patch.object(private_bot_control, 'send_template_card', side_effect=self._mock_send_template_card),
            mock.patch.object(private_bot_control, 'send_markdown', side_effect=self._mock_send_markdown),
            mock.patch.object(private_bot_control, 'send_stream', side_effect=self._mock_send_stream),
        ):
            # 1. Bare /new with AGY online -> dual-engine card
            with business_queue.db(self.root, True) as c:
                it1 = _make_item(self.owner, 'm-new-dual', '/new')
                business_queue.insert_source(c, it1)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-dual', '/new'), it1, 200.0)
            focus_chat.process_once(self.root)
            card = self.sent_template_cards[-1][1]
            selects = {s['question_key']: s for s in card['select_list']}
            with business_queue.db(self.root) as c:
                maps = json.loads(c.execute('SELECT payload_json FROM interactive_cards WHERE task_id=?',(card['task_id'],)).fetchone()[0])['maps']
            self.assertEqual(list(maps['new_project'].values()), ['proj-1','agy::agy-proj-1'])
            self.assertIn('agy::pro', maps['new_model'].values())

            # 2. /new agy -> 2-dropdown AGY card
            with business_queue.db(self.root, True) as c:
                it2 = _make_item(self.owner, 'm-new-agy-card', '/new agy')
                business_queue.insert_source(c, it2)
                business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-agy-card', '/new agy'), it2, 201.0)
            focus_chat.process_once(self.root)
            agy_card = self.sent_template_cards[-1][1]
            self.assertEqual([s['question_key'] for s in agy_card['select_list']], ['new_project', 'new_model'])

            # 3. Card submit with agy:: project but T3 model -> smartly maps to AGY pro
            card_dir = self.root / 'card-events'
            card_dir.mkdir(parents=True, exist_ok=True)
            import interactive_cards
            choices = {'new_project':'agy::agy-proj-1','new_model':'antigravity::gemini-4-neon','new_effort':'high'}
            selected = {q:[next(k for k,v in maps[q].items() if v == value)] for q,value in choices.items()}
            self.assertTrue(interactive_cards.consume(self.root,dict(sender=self.owner,chatid=self.owner,chattype='single',
                bot_channel='private_bot',task_id=card['task_id'],event_key='focus_new_submit',selected_map=selected)))
            focus_chat.process_once(self.root)
            self.assertIn('🆕 已选定 [AGY]：DesktopProj · `pro`', self.sent_cards[-1][1])
            with business_queue.db(self.root) as c:
                sess = c.execute('SELECT pending_new_spec_json FROM focus_sessions WHERE owner_chat=?', (self.owner,)).fetchone()
            self.assertEqual(json.loads(sess['pending_new_spec_json'])['engine'], 'agy')

            # 4. /new agy <prompt> -> creates AGY conversation, streams progress, delivers reply
            self.sent_cards.clear()
            self.stream_calls.clear()
            fake_clock = [3000.0]
            with mock.patch.object(focus_chat.time, 'time', side_effect=lambda: fake_clock[0]):
                with business_queue.db(self.root, True) as c:
                    it3 = _make_item(self.owner, 'm-new-agy-prompt', '/new agy 检查侧边栏状态')
                    business_queue.insert_source(c, it3)
                    business_queue.ingest_new(c, self.root, _make_row(self.owner, 'm-new-agy-prompt', '/new agy 检查侧边栏状态'), it3, 3000.0)
                self.assertTrue(focus_chat.process_once(self.root))
                created_conv_id = [c for c in self.sidecar_state.conversations if c.startswith('conv-new-')][-1]
                tpath = antigravity_client._transcript_path(self.agy_home, created_conv_id)
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_text(
                    json.dumps({'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '检查侧边栏状态'}) + '\n'
                    + json.dumps({'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': '"app.py"'}}]}) + '\n',
                    encoding='utf-8',
                )
                fake_clock[0] = 3004.0
                focus_chat.process_once(self.root)
                self.assertTrue(any('📖 读取 app.py' in sc['content'] for sc in self.stream_calls))

                # Complete turn in transcript + sidecar
                tpath.write_text(
                    tpath.read_text(encoding='utf-8')
                    + json.dumps({'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '侧边栏运行正常。'}) + '\n',
                    encoding='utf-8',
                )
                self.sidecar_state.conversations[created_conv_id]['state']['runState'] = 'RUN_STATE_IDLE'
                fake_clock[0] = 3006.0
                focus_chat.process_once(self.root)
                fake_clock[0] = 3008.5
                self.assertFalse(focus_chat.process_once(self.root))
                self.assertTrue(self.stream_calls[-1]['finish'])
                self.assertIn('侧边栏运行正常。', self.stream_calls[-1]['content'])

            # 5. /who and /stop while focused on AGY
            self.sent_cards.clear()
            with business_queue.db(self.root, True) as c:
                for mid, txt, ts in (('m-agy-who', '/who', 3010.0), ('m-agy-stop', '/stop', 3011.0)):
                    it = _make_item(self.owner, mid, txt)
                    business_queue.insert_source(c, it)
                    business_queue.ingest_new(c, self.root, _make_row(self.owner, mid, txt), it, ts)
            self.sidecar_state.conversations[created_conv_id]['state']['runState'] = 'RUN_STATE_RUNNING'
            focus_chat.process_once(self.root)
            self.assertIn('Antigravity 桌面端', self.sent_cards[0][1])
            self.assertIn('暂不支持远程中断', self.sent_cards[1][1])


class SelfUpdateSidecarTests(unittest.TestCase):
    def test_packaged_sidecar_isolated_loopback(self):
        import os
        import subprocess
        import shutil
        import time
        import urllib.request
        import urllib.error
        import bridge_control
        module = Path(__file__).resolve().parent / 'sidecar/wecom_bridge_sidecar/main.mjs'
        if not module.is_file():
            module = Path(__file__).resolve().parent.parent / 'sidecar/wecom_bridge_sidecar/main.mjs'
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ,'ANTIGRAVITY_SIDECAR_APP_DATA_DIR':tmp,'WECOM_BRIDGE_SIDECAR_PORT':'0',
                   'ANTIGRAVITY_LS_ADDRESS':'','ANTIGRAVITY_CSRF_TOKEN':'','ANTIGRAVITY_AGENTAPI_EXE':'',
                   'HOME':tmp,'USERPROFILE':tmp}
            launcher = str(bridge_control.NODE) if bridge_control.NODE.is_file() else shutil.which('node')
            node = subprocess.check_output([launcher, '-p', 'process.execPath'], text=True, timeout=5).strip()
            proc = subprocess.Popen([node, str(module)],
                env=env,cwd=tmp,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                endpoint=Path(tmp)/'sidecar_data/wecom_bridge_sidecar/bridge_endpoint.json'
                deadline=time.monotonic()+5
                while not endpoint.is_file() and proc.poll() is None and time.monotonic()<deadline:
                    time.sleep(.03)
                data=json.loads(endpoint.read_text(encoding='utf8'))
                self.assertEqual(data['host'],'127.0.0.1')
                url=f"http://127.0.0.1:{data['port']}/health"
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(url,timeout=2)
                self.assertEqual(err.exception.code,401)
                err.exception.close()
                request=urllib.request.Request(url,headers={'Authorization':'Bearer '+data['token']})
                with urllib.request.urlopen(request,timeout=2) as response:
                    self.assertTrue(json.load(response)['ok'])
            finally:
                proc.terminate()
                proc.communicate(timeout=5)

    def test_verify_bridge_syntax_checks_sidecar_mjs(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / 'bridge').mkdir()
            (repo / 'bridge' / 'ok.py').write_text('X = 1\n', encoding='utf-8')
            sidecar_dir = repo / 'sidecar' / 'wecom_bridge_sidecar'
            sidecar_dir.mkdir(parents=True)
            (sidecar_dir / 'main.mjs').write_text('const broken = (;\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                bridge_updater.verify_staged_bundle(repo, {}, set())


if __name__ == '__main__':
    unittest.main()
