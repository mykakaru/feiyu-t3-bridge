
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import status_board
import t3_context_watch as watch


def line(obj):
    return json.dumps(obj).encode() + b'\n'


def planner(idx, inp=100, cached=300):
    return line(dict(type='PLANNER_RESPONSE', step_index=idx, input_tokens=inp, cache_read_tokens=cached))


def token(inp, cached, cumulative):
    return line(dict(type='event_msg', payload=dict(type='token_count', info=dict(model_context_window=258400,
        last_token_usage=dict(input_tokens=inp, cached_input_tokens=cached),
        total_token_usage=dict(input_tokens=cumulative, output_tokens=30, total_tokens=cumulative+30)))))


class ContextWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(tmp)
        userdata = self.root / 'userdata'
        userdata.mkdir()
        self.db = self.enterContext(closing(sqlite3.connect(userdata / 'statev2.sqlite', isolation_level=None)))
        self.db.executescript("""
            CREATE TABLE orchestration_v2_projection_threads(thread_id,title,active_provider_thread_id,
                updated_at,archived_at,deleted_at);
            CREATE TABLE orchestration_v2_projection_provider_threads(thread_id,provider_thread_id,
                driver,payload_json,last_run_ordinal,updated_at);
            CREATE TABLE orchestration_v2_projection_runs(thread_id,ordinal,requested_at,completed_at);
            CREATE TABLE orchestration_v2_projection_messages(thread_id,role,payload_json,created_at);
        """)
        self.enterContext(patch.object(watch.t3_client, 't3_home', return_value=self.root))
        self.enterContext(patch.object(Path, 'home', return_value=self.root))
        self.enterContext(patch.dict(watch._indexes, clear=True))

    def session(self, tid='a', driver='antigravity', title='search ARC', usage=None):
        native = 'a11ce000-1111-4222-8333-' + tid.encode().hex().zfill(12)
        now = datetime.now(timezone.utc).isoformat()
        self.db.execute('insert into orchestration_v2_projection_threads values (?,?,?,?,null,null)',
                        (tid, title, tid, now))
        self.db.execute('insert into orchestration_v2_projection_provider_threads values (?,?,?,?,1,?)',
                        (tid,tid,driver,json.dumps(dict(nativeThreadRef=dict(nativeId=native),contextUsage=usage)),now))
        if driver == 'codex':
            path = self.root / '.codex/sessions/2026/11/29' / f'rollout-2026-11-29-{native}.jsonl'
        else:
            path = self.root / 'userdata/providers/antigravity/p/antigravity-acp/brain' / native / '.system_generated/logs/transcript.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(line(dict(type='session_meta',payload=dict(id=native))) if driver == 'codex' else b'')
        return path

    def row(self):
        return watch.sweep(self.root)['threads']['a']

    def test_antigravity_steps_and_unchanged_zero_body_reads(self):
        path = self.session(usage=dict(usedTokens=380000))
        path.write_bytes(planner(0) + planner(1) + planner(0, 200))
        row = self.row()
        self.assertEqual((row['uncached'], row['cached'], row['total_input'], row['requests']), (300,600,900,2))
        self.assertAlmostEqual(row['cache_hit_ratio'], 2/3)
        self.assertEqual((row['used_tokens'], row['context_window'], row['risk_level']), (380000,1048576,'watch'))
        with patch.object(watch, '_read', side_effect=AssertionError('unchanged file read')):
            self.assertEqual(self.row()['requests'], 2)

    def test_codex_identity_accounting_and_window(self):
        path = self.session(driver='codex')
        meta = path.read_bytes()
        body = token(70000,60000,70000) + token(100000,80000,170000) + token(70000,60000,70000)
        path.write_bytes(line(dict(type='session_meta',payload=dict(id='wrong'))) + body)
        self.assertIsNone(self.row()['current_tokens'])
        path.write_bytes(meta + body)
        row = self.row()
        self.assertEqual((row['used_tokens'],row['cached'],row['uncached'],row['total_input'],row['requests']),
                         (100000,140000,30000,170000,2))
        self.assertEqual((row['token_source'],row['remaining_tokens'],row['risk_level']),
                         ('codex_rollout_last_request',158400,'watch'))
        self.assertAlmostEqual(row['window_ratio'],100000/258400)

    def test_partial_truncate_rotate_and_same_size_rewrite(self):
        path = self.session()
        path.write_bytes(planner(1) + planner(2)[:-3])
        self.assertEqual(self.row()['requests'], 1)
        with path.open('ab') as f:
            f.write(planner(2)[-3:])
        self.assertEqual(self.row()['requests'], 2)
        path.write_bytes(planner(4, 555))
        self.assertEqual(self.row()['uncached'], 555)
        other = path.with_suffix('.new')
        other.write_bytes(planner(8, 666))
        os.replace(other, path)
        self.assertEqual(self.row()['uncached'], 666)
        stamp = path.stat().st_mtime_ns
        path.write_bytes(planner(9, 777))
        os.utime(path, ns=(stamp,stamp+10000000))
        self.assertEqual(self.row()['uncached'], 777)

    def test_sqlite_lock_and_missing_preserve_last_observation(self):
        self.session()
        before = watch.sweep(self.root)
        self.db.execute('begin exclusive')
        try:
            with patch.object(watch,'_read',side_effect=AssertionError):
                locked = watch.sweep(self.root)
        finally:
            self.db.rollback()
        self.assertIn('locked',locked.pop('db_skipped_reason'))
        self.assertEqual(locked, {k:v for k,v in before.items() if k != 'db_skipped_reason'})
        with patch.object(watch.t3_client,'t3_home',return_value=self.root/'absent'):
            skip = watch.sweep(self.root)
        self.assertEqual(skip['threads'],before['threads'])
        self.assertTrue(skip['db_skipped_reason'])

    def test_sqlite_closed_before_log_access(self):
        self.session().write_bytes(planner(1))
        conn = watch.t3_client._projection(self.root)
        read = watch._read
        def checked(stream, limit):
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute('select 1')
            return read(stream, limit)
        with patch.object(watch.t3_client,'_projection',return_value=conn), patch.object(watch,'_read',checked):
            self.assertEqual(self.row()['requests'],1)

    def test_rollout_discovered_after_miss_and_shared_cursor(self):
        path = self.session(driver='codex')
        data = path.read_bytes() + token(30000,1000,30000)
        path.unlink()
        self.assertIsNone(self.row()['used_tokens'])
        path.write_bytes(data)
        self.db.execute("""insert into orchestration_v2_projection_threads
            select 'other','桥接',active_provider_thread_id,updated_at,null,null
            from orchestration_v2_projection_threads where thread_id='a'""")
        with patch.object(watch,'_read',wraps=watch._read) as read:
            threads = watch.sweep(self.root)['threads']
        self.assertEqual(read.call_count,1)
        self.assertEqual([entry['used_tokens'] for entry in threads.values()],[30000,30000])
        self.assertEqual(len(json.loads((self.root/watch.STATE).read_bytes())['files']),1)

    def test_first_message_marker_at_end_and_later_media_call(self):
        path = self.session(driver='codex')
        synthetic = '# AGENTS.md instructions\n<INSTRUCTIONS>动画研究</INSTRUCTIONS>'
        self.db.execute('insert into orchestration_v2_projection_messages values (?,?,?,?)',
                        ('a','user',json.dumps(dict(text=synthetic)),0))
        self.assertEqual(self.row()['classification'],'unknown')
        self.db.execute('update orchestration_v2_projection_messages set payload_json=?',
                        (json.dumps(dict(text='x'*10000+' [protected]')),))
        self.assertEqual(self.row()['classification'],'protected')
        self.assertTrue(watch._protected_call('mcp__media__read_video',{'id':'clip'}))
        with path.open('ab') as stream:
            stream.write(line(dict(type='response_item',payload=dict(type='function_call',
                              name='mcp__media__read_video',arguments='{"id":"clip"}'))))
        self.row()
        cur = next(c for c in json.loads((self.root/watch.STATE).read_bytes())['files'].values()
                   if c['path']==str(path))
        self.assertTrue(cur['protected'])

    def test_budget_and_backlog_draining(self):
        paths = [self.session(str(i)) for i in range(10)]
        for path in paths:
            path.write_bytes(planner(1))
        with patch.object(watch,'SECONDS',30):
            self.assertEqual(watch.sweep(self.root)['backlog'],2)
            self.assertEqual(watch.sweep(self.root)['backlog'],0)
            with paths[0].open('ab') as f:
                f.write(b' \n' * (watch.MAX_BYTES//2) + planner(2))
            with patch.object(watch,'_read', wraps=watch._read) as read:
                observed = watch.sweep(self.root)
            self.assertEqual(sum(call.args[1] for call in read.call_args_list),1048576)
            self.assertEqual(observed['backlog'],1)
            self.assertEqual(watch.sweep(self.root)['threads']['0']['requests'],2)

    def test_soft_deadline_defers_body_reads(self):
        for k in 'abc':
            self.session(k).write_bytes(planner(1))
        with patch.object(watch,'SECONDS',0), patch.object(watch,'_read',side_effect=AssertionError):
            self.assertEqual(watch.sweep(self.root)['backlog'],3)
        self.assertEqual(watch.sweep(self.root)['backlog'],0)

    def test_fidelity_upgrades_survive_rename_switch_and_archive(self):
        path = self.session(title='ARC search U4 逆向 视频帧率')
        self.assertEqual(self.row()['classification'],'unknown')
        self.db.execute("update orchestration_v2_projection_threads set title='iWiki 桥接'")
        self.assertEqual(self.row()['classification'],'standard')
        path.write_bytes(line(dict(type='PLANNER_RESPONSE',tool_calls=[
            dict(name='run_command',args={'cmd':'Get-Content skills/jump-design/SKILL.md'})])))
        self.assertEqual(self.row()['classification'],'protected')
        self.db.execute("update orchestration_v2_projection_threads set archived_at=1")
        self.assertFalse(watch.sweep(self.root)['threads'])
        self.db.execute("update orchestration_v2_projection_threads set archived_at=null,title='quota'")
        self.db.execute("update orchestration_v2_projection_provider_threads set driver='codex'")
        self.assertEqual(self.row()['classification'],'protected')
        for text in ['[protected]','高保真','HIGH-FIDELITY','角色IK','root motion','停步']:
            self.assertEqual(watch._classify(None,text),'protected')
        self.assertTrue(watch._protected_call('mcp__ue__inspect_anim_sequence',{}))
        self.assertTrue(watch._protected_call('read_file',{'path':'clip.mp4'}))

    def test_risk_boundaries(self):
        for mode,used,window,idle,expected in [
            ('unknown',300000,None,3600,'high_cold_risk'),('unknown',299999,None,3600,'ok'),
            ('protected',300000,1000000,3599,'watch'),('protected',300000,1000000,3600,'high_cold_risk'),
            ('standard',160000,1000000,1499,'ok'),('standard',160000,None,1500,'high_cold_risk'),
            ('standard',160000,1000000,1500,'high_cold_risk'),('standard',180000,1000000,0,'watch'),
            ('protected',20000,100000,0,'watch'),('standard',None,258400,99999,'ok')]:
            self.assertEqual(watch._grade(mode,used,window,idle)[2],expected)

    def test_latest_run_and_small_window_drive_live_grade(self):
        path = self.session(driver='codex',title='iWiki')
        with path.open('ab') as f:
            f.write(token(50000,30000,50000))
        self.db.execute("update orchestration_v2_projection_threads set updated_at='2025-01-01T00:00:00Z'")
        self.assertEqual(self.row()['risk_level'],'high_cold_risk')
        self.db.execute('insert into orchestration_v2_projection_runs values (?,1,?,null)',
                        ('a',datetime.now(timezone.utc).isoformat()))
        observed = self.row()
        self.assertLess(observed['idle_sec'],30)
        self.assertEqual(observed['risk_level'],'watch')

    def test_board_bytes_and_snapshot_load(self):
        rows = [dict(thread_id=k,title=k,status='running') for k in 'abc']
        case = dict(bot_channel='private_bot',chat='owner',sender='owner')
        def render(entries):
            with closing(sqlite3.connect(':memory:')) as conn, patch.object(status_board.secrets,'choice',return_value='Z'):
                status_board.install(conn)
                return status_board.freeze(conn,case,'在线',rows,entries).encode()
        bare = render({})
        entries = dict(a=dict(risk_level='ok',used_tokens=300), b=dict(risk_level='watch',used_tokens=None))
        self.assertEqual(render(entries),bare)
        entries['b'] = dict(risk_level='watch',used_tokens=380000,classification='protected')
        entries['c'] = dict(risk_level='high_cold_risk',used_tokens=180000,context_window=258400)
        expected = bare.decode()
        for title, badge in [('b', '380K·保护'), ('c', '180K/258K·冷风险')]:
            row = f' · {title}\n    状态：运行中'
            self.assertEqual(expected.count(row), 1)
            expected = expected.replace(row, f'{row} [{badge}]')
        self.assertEqual(render(entries), expected.encode())
        path = self.root / watch.STATUS
        for raw in (None,b'[',b'[]',b'{"threads":true}'):
            if raw:
                path.write_bytes(raw)
            self.assertEqual(status_board.load_context_watch(self.root),{})
        path.write_bytes(line(dict(threads=entries)))
        self.assertEqual(status_board.load_context_watch(self.root),entries)
