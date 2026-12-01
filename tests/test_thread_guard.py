"""Offline unit tests for 401 OAuth auto-reconnect, failure alerts, and stall watch."""
import sys as _sys
from pathlib import Path as _Path
_BRIDGE_DIR = str(_Path(__file__).resolve().parent.parent / 'bridge')
if _BRIDGE_DIR not in _sys.path:
    _sys.path.insert(0, _BRIDGE_DIR)
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import ambiguity_gate
import private_bot_control
import t3_client as client
import t3_dispatch as dispatch
import t3_thread_guard as guard
import test_t3_bridge as fixtures


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class ThreadGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1_800_000_000.0
        self.cfg = dict(
            quota_relay_enabled=True,
            auth_reconnect_enabled=True,
            auth_reconnect_max_attempts=2,
            auth_reconnect_cooldown_seconds=60,
            auth_reconnect_daily_cap=24,
            auth_reconnect_recency_seconds=7200,
            auth_reconnect_notify_after_seconds=1800,
            thread_failure_alert_enabled=True,
            thread_failure_alert_recency_seconds=7200,
            stall_watch_enabled=True,
            stall_watch_threshold_seconds=1800,
            tasks_root=str(self.root / 'tasks'),
            t3_project_id='p-feiyu',
            t3_home=str(self.root / 'fixture-home'),
        )
        self.configure()
        self.project = dict(project_id='p-manual', title='No project', workspace_root=str(self.root))
        self.enterContext(patch.object(client, 'list_active_projects', return_value=[self.project]))
        self.ask = self.enterContext(patch.object(private_bot_control, 'ask_owner', return_value={'success': True}))
        self.auth = self.enterContext(patch.object(private_bot_control, 'status', return_value={'authenticated': True}))
        self.send = self.enterContext(
            patch.object(client, 'send_message', return_value={'exit_code': 0, 'thread_id': 't1', 'run_id': 'r-next'})
        )
        self.threads = {}
        self.runtimes = {}
        self.enterContext(
            patch.object(
                client,
                'list_threads',
                side_effect=lambda root, p, **kw: [
                    v['thread'] for v in self.threads.values() if v['thread']['projectId'] == p
                ],
            )
        )
        self.enterContext(patch.object(client, 'show_thread', side_effect=lambda root, tid, **kw: self.threads[tid]))
        self.inspect_patch = self.enterContext(
            patch.object(
                client,
                'inspect_thread_runtime',
                side_effect=lambda root, tid, **kw: self.runtimes.get(tid, {}),
            )
        )
        with guard._db(self.root) as db:
            db.execute("UPDATE thread_guard_meta SET value=? WHERE key='guard_enabled_at'", (_iso(self.now - 3600),))

    def configure(self, **kwargs):
        self.cfg.update(kwargs)
        (self.root / 't3-bridge-config.json').write_text(json.dumps(self.cfg), encoding='utf-8')

    def add_thread(self, tid='t1', status='failed', run_id='r1', updated_offset=-20, completed_offset=-20,
                   error_msg='UNAUTHENTICATED (code 401): Request had invalid authentication credentials',
                   banner='', **extra):
        th = dict(
            threadId=tid,
            projectId='p-manual',
            latestRunId=run_id,
            title='测试线程',
            status=status,
            updatedAt=_iso(self.now + updated_offset),
            model='gemini-4-neon',
            providerInstanceId='antigravity',
            lastError=error_msg if status in ('failed', 'error') else None,
        )
        th.update(extra)
        msgs = []
        if banner:
            msgs.append({'role': 'assistant', 'runId': run_id, 'text': banner})
        self.threads[tid] = {'thread': th, 'messages': msgs}
        is_401 = '401' in error_msg or 'UNAUTHENTICATED' in error_msg
        self.runtimes[tid] = {
            'run_status': status,
            'completed_at': _iso(self.now + completed_offset) if status in ('failed', 'error') else None,
            'error_items': ([{'code': 'UNAUTHENTICATED', 'message': error_msg}] if is_401 else [{'message': error_msg}]) if error_msg and status in ('failed', 'error') else [],
            'user_stopped': False,
            'subagents': [],
        }
        return th

    def test_classify_auth_failure_and_validation_guard(self):
        s1 = guard.classify_auth_failure(
            'failed',
            error_items=[{'code': 'UNAUTHENTICATED', 'message': 'Request had invalid authentication credentials'}],
        )
        self.assertTrue(s1['is_auth_401'])
        self.assertFalse(s1['validation_required'])

        s2 = guard.classify_auth_failure(
            'failed',
            error_text='VALIDATION_REQUIRED: please verify your account in browser',
        )
        self.assertFalse(s2['is_auth_401'])
        self.assertTrue(s2['validation_required'])

        s3 = guard.classify_auth_failure('failed', assistant_text='We discussed HTTP 401 earlier.\nBuild failed.')
        self.assertFalse(s3['is_auth_401'])

        s4 = guard.classify_auth_failure('failed', error_items=[{'class': 'tool_error', 'message': 'HTTP 401'}])
        self.assertFalse(s4['is_auth_401'])

    def test_401_silent_when_outage_within_30m_and_reports_when_over_30m(self):
        self.add_thread('t-short', updated_offset=-15, completed_offset=-15)
        guard.sweep_all_threads(self.root, now=self.now)
        self.send.assert_called_once()
        self.ask.assert_not_called()

        self.send.reset_mock()
        self.add_thread('t-long', updated_offset=-2100, completed_offset=-2100)
        guard.sweep_all_threads(self.root, now=self.now)
        self.send.assert_called_once()
        self.ask.assert_called_once()
        self.assertIn('35', self.ask.call_args.args[2])
        self.assertEqual(self.ask.call_args.args[1], 't-long')

    def test_401_cooldown_circuit_breaker_and_healthy_streak_reset(self):
        self.add_thread('t1', run_id='r1', updated_offset=-10, completed_offset=-10)
        guard.sweep_all_threads(self.root, now=self.now)
        self.assertEqual(self.send.call_count, 1)

        # Within 60s cooldown -> skipped cleanly
        self.add_thread('t1', run_id='r2', updated_offset=-5, completed_offset=-5)
        guard.sweep_all_threads(self.root, now=self.now + 30)
        self.assertEqual(self.send.call_count, 1)

        # After 60s cooldown -> 2nd attempt succeeds silently
        guard.sweep_all_threads(self.root, now=self.now + 65)
        self.assertEqual(self.send.call_count, 2)
        self.ask.assert_not_called()

        # 3rd consecutive failure -> breaker trips and alerts owner
        self.add_thread('t1', run_id='r3', updated_offset=-5, completed_offset=-5)
        guard.sweep_all_threads(self.root, now=self.now + 130)
        self.assertEqual(self.send.call_count, 2)
        self.ask.assert_called_once()
        self.assertIn('连续失败 2 次', self.ask.call_args.args[2])

        # Subsequent completed run resets streak
        self.add_thread('t1', run_id='r4', updated_offset=-5, completed_offset=-5)
        self.runtimes['t1']['last_completed_at'] = _iso(self.now + 140)
        guard.sweep_all_threads(self.root, now=self.now + 200)
        self.assertEqual(self.send.call_count, 3)

    def test_validation_required_never_retries_and_alerts_once(self):
        self.add_thread('tv', error_msg='VALIDATION_REQUIRED: please verify your account')
        guard.sweep_all_threads(self.root, now=self.now)
        guard.sweep_all_threads(self.root, now=self.now + 30)
        self.send.assert_not_called()
        self.ask.assert_called_once()
        self.assertIn('VALIDATION_REQUIRED', self.ask.call_args.args[2])

    def test_non_quota_failure_alerts_once_and_skips_user_stopped_child_and_quota(self):
        self.add_thread('t-err', error_msg='Codex workspace conflict')
        self.add_thread('t-stop', error_msg='interrupted')
        self.runtimes['t-stop']['user_stopped'] = True
        self.add_thread('t-child', parentThreadId='t-err', error_msg='boom')
        self.add_thread('t-quota', error_msg='HTTP 429 resource_exhausted')

        guard.sweep_all_threads(self.root, now=self.now)
        guard.sweep_all_threads(self.root, now=self.now + 30)
        self.ask.assert_called_once()
        self.assertEqual(self.ask.call_args.args[1], 't-err')
        self.assertIn('Codex workspace conflict', self.ask.call_args.args[2])

    def test_stall_watch_alerts_at_30m_and_respects_active_subagent_and_waiting(self):
        self.add_thread('t-stalled', status='running', run_id='rs1', error_msg='')
        self.runtimes['t-stalled']['last_turn_item_at'] = _iso(self.now - 1850)
        self.runtimes['t-stalled']['run_requested_at'] = _iso(self.now - 2400)

        self.add_thread('t-sub-active', status='running', run_id='rs2', error_msg='')
        self.runtimes['t-sub-active']['last_turn_item_at'] = _iso(self.now - 2000)
        self.runtimes['t-sub-active']['subagent_last_activity_at'] = _iso(self.now - 120)

        self.add_thread('t-waiting', status='running', run_id='rs3', error_msg='', pendingRequestCount=1)
        self.runtimes['t-waiting']['last_turn_item_at'] = _iso(self.now - 2500)

        guard.sweep_all_threads(self.root, now=self.now)
        guard.sweep_all_threads(self.root, now=self.now + 30)
        self.ask.assert_called_once()
        self.assertEqual(self.ask.call_args.args[1], 't-stalled')
        self.assertIn('疑似卡死', self.ask.call_args.args[2])

class ClientRuntimeTests(unittest.TestCase):
    def test_inspect_thread_runtime_reads_activity_and_subagent_timestamps(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / 'real-home'
        (home / 'userdata').mkdir(parents=True)
        (root / 't3-bridge-config.json').write_text(json.dumps(dict(t3_home=str(home))), encoding='utf-8')
        db = sqlite3.connect(home / 'userdata' / 'statev2.sqlite')
        try:
            db.executescript("""
            CREATE TABLE orchestration_v2_projection_runs(thread_id,run_id,ordinal,provider_instance_id,status,requested_at,completed_at,payload_json);
            INSERT INTO orchestration_v2_projection_runs VALUES
              ('p1','r0',1,'antigravity','completed','2026-11-26T10:00:00Z','2026-11-26T10:15:00Z','{}'),
              ('p1','r1',2,'antigravity','running','2026-11-26T11:00:00Z',NULL,'{"modelSelection":{"model":"gemini-4-neon"}}');
            CREATE TABLE orchestration_v2_projection_turn_items(thread_id,run_id,type,ordinal,updated_at,payload_json);
            INSERT INTO orchestration_v2_projection_turn_items VALUES
              ('p1','r1','assistant_message',1,'2026-11-26T11:05:00Z','{"text":"working"}'),
              ('child1','cr1','command_execution',1,'2026-11-26T11:29:00Z','{}');
            CREATE TABLE orchestration_v2_projection_subagents(thread_id,child_thread_id,provider_instance_id,status,started_at,updated_at,completion_delivery_state,payload_json);
            INSERT INTO orchestration_v2_projection_subagents VALUES
              ('p1','child1','codex','running','2026-11-26T11:04:00Z','2026-11-26T11:20:00Z','pending','{"title":"helper"}');
            CREATE TABLE orchestration_v2_projection_threads(thread_id,payload_json);
            CREATE TABLE orchestration_v2_projection_messages(thread_id,role,created_at,payload_json);
            """)
            db.commit()
        finally:
            db.close()
        rt = client.inspect_thread_runtime(root, 'p1', run_id='r1')
        self.assertEqual(rt['last_completed_at'], '2026-11-26T10:15:00Z')
        self.assertEqual(rt['run_requested_at'], '2026-11-26T11:00:00Z')
        self.assertEqual(rt['last_turn_item_at'], '2026-11-26T11:05:00Z')
        self.assertEqual(rt['subagent_last_activity_at'], '2026-11-26T11:29:00Z')


class FeiyuAuthReconnectTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.FeiyuT3BridgeTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        cfg = client.load_config(self.root)
        self.fx.put('t3-bridge-config.json', dict(cfg, quota_relay_enabled=True, auth_reconnect_enabled=True, t3_home=str(self.root / 'fake-home')))
        self.fx.drop_msg('auth-msg', '请检查本地状态。')
        fixtures.work.reconcile(self.root)
        self.cid = fixtures.work.key('auth-msg')
        self.assertTrue(self.fx.tick_without_process())
        self.th = dict(
            threadId='triage-401',
            latestRunId='r1',
            runCount=1,
            status='failed',
            providerInstanceId='antigravity',
            model='gemini-4-hydrogen',
            projectId='proj-feiyu-test',
            lastError='UNAUTHENTICATED (code 401): Request had invalid authentication credentials',
        )
        self.info = dict(thread=self.th, messages=[dict(role='assistant', runId='r1', text='UNAUTHENTICATED (code 401)')])
        self.enterContext(patch.object(private_bot_control, 'ask_owner', side_effect=AssertionError('should stay silent <=30m')))
        self.enterContext(patch.object(private_bot_control, 'status', return_value={'authenticated': True}))

    def test_feiyu_401_reconnects_same_thread_silently_and_waits_past_stale_run(self):
        polls = [
            {'thread': dict(self.th, status='failed', latestRunId='r1', runCount=1), 'messages': self.info['messages']},
            {
                'thread': dict(self.th, status='completed', latestRunId='r2', runCount=2, lastError=None),
                'messages': [
                    dict(
                        role='assistant',
                        runId='r2',
                        text=ambiguity_gate.JSON_START + '{"action":"COMPLETED","final_answer":"重连完成"}' + ambiguity_gate.JSON_END,
                    )
                ],
            },
        ]
        with patch.object(
            client,
            'start_thread',
            return_value=dict(exit_code=1, thread_id='triage-401', run_id='r1', status='failed', error=self.th['lastError'], raw=self.info),
        ), patch.object(
            client,
            'send_message',
            return_value=dict(exit_code=0, thread_id='triage-401', run_id=None),
        ) as send, patch.object(
            client,
            'show_thread',
            side_effect=polls,
        ), patch.object(
            client,
            'inspect_thread_runtime',
            return_value={'completed_at': dispatch.stamp(), 'user_stopped': False, 'error_items': [{'code': 'UNAUTHENTICATED'}]},
        ), patch.object(time, 'sleep'):
            self.assertTrue(dispatch.run_job(self.root, self.cid, self.fx.t3_job(self.cid)['lease']))

        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], 'triage-401')
        job = self.fx.t3_job(self.cid)
        self.assertEqual((job['state'], job['t3_thread_id']), ('completed', 'triage-401'))
        receipt = json.loads((Path(job['workspace']) / 'completion.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['t3_thread_id'], 'triage-401')
        self.assertEqual((Path(job['workspace']) / 'result.txt').read_text(encoding='utf-8').strip(), '重连完成')


if __name__ == '__main__':
    unittest.main()
