"""Unit tests for Feiyu Bridge high-availability watchdog, stall detection,
job-escaped delegation, and T3 self-healing escalation."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import t3_self_heal
import watchdog
import win_runtime


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class SelfHealAndWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        (self.root / 'queue').mkdir()
        (self.root / 't3-bridge-config.json').write_text(json.dumps({
            't3_project_id': 'proj-feiyu-test',
            't3_home': str(self.root / 'fixture-home'),
        }), encoding='utf-8')

    def tearDown(self):
        self.td.cleanup()

    def _init_business_db(self, intake_names=(), receipts=()):
        conn = sqlite3.connect(self.root / 'business.sqlite3')
        conn.execute('CREATE TABLE intake_files(name TEXT PRIMARY KEY, signature TEXT NOT NULL)')
        conn.execute('CREATE TABLE chat_receipts(case_id TEXT, phase TEXT, state TEXT, due REAL, attempts INTEGER DEFAULT 0)')
        for name in intake_names:
            conn.execute('INSERT INTO intake_files(name, signature) VALUES(?, ?)', (name, 'sig'))
        for r in receipts:
            conn.execute('INSERT INTO chat_receipts(case_id, phase, state, due, attempts) VALUES(?, ?, ?, ?, ?)', r)
        conn.commit()
        conn.close()

    def test_01_classify_daemon_states(self):
        now = 1795260000.0
        ok_d = {'state': 'running', 'updated_at': _iso(now - 3)}
        ok_disp = {'state': 'running', 'updated_at': _iso(now - 4)}
        self.assertEqual(watchdog.classify_daemon(ok_d, ok_disp, now), 'healthy')
        self.assertEqual(watchdog.classify_daemon(ok_d, ok_disp, now, stop=True), 'paused')
        self.assertEqual(watchdog.classify_daemon({'state': 'running', 'updated_at': _iso(now - 30)}, ok_disp, now), 'dead_or_stale')
        self.assertEqual(watchdog.classify_daemon(ok_d, {'state': 'running', 'updated_at': _iso(now - 40)}, now), 'dead_or_stale')
        self.assertEqual(watchdog.classify_daemon(ok_d, ok_disp, now, stall_info={'stalled': True}), 'stalled')

    def test_02_end_to_end_stall_detection(self):
        now = time.time()
        self._init_business_db(intake_names=['consumed.json'])

        # 1. Consumed file is never stalled
        p_ok = self.root / 'queue' / 'consumed.json'
        p_ok.write_text('{}', encoding='utf-8')
        os.utime(p_ok, (now - 120, now - 120))
        res = watchdog.detect_end_to_end_stall(self.root, now)
        self.assertFalse(res['stalled'])

        # 2. Brand-new file (< 60s) is not stalled yet
        p_new = self.root / 'queue' / 'fresh.json'
        p_new.write_text('{}', encoding='utf-8')
        os.utime(p_new, (now - 15, now - 15))
        res = watchdog.detect_end_to_end_stall(self.root, now)
        self.assertFalse(res['stalled'])

        # 3. Ancient file (> 15min) is ignored (handled by pending_expiry)
        p_old = self.root / 'queue' / 'ancient.json'
        p_old.write_text('{}', encoding='utf-8')
        os.utime(p_old, (now - 1200, now - 1200))
        res = watchdog.detect_end_to_end_stall(self.root, now)
        self.assertFalse(res['stalled'])

        # 4. Unconsumed file aged 90s triggers stall
        p_stuck = self.root / 'queue' / 'stuck.json'
        p_stuck.write_text('{}', encoding='utf-8')
        os.utime(p_stuck, (now - 90, now - 90))
        res = watchdog.detect_end_to_end_stall(self.root, now)
        self.assertTrue(res['stalled'])
        self.assertEqual(res['reason'], 'queue_unconsumed:1')

        # 5. Receipt stuck in 'ready' for > 60s triggers stall even when queue is clean
        p_stuck.unlink()
        self._init_business_db_add_receipt('w_case1', 'first', 'ready', now - 90, 0)
        res = watchdog.detect_end_to_end_stall(self.root, now)
        self.assertTrue(res['stalled'])
        self.assertEqual(res['reason'], 'receipt_stuck:1')

    def _init_business_db_add_receipt(self, cid, phase, state, due, attempts):
        conn = sqlite3.connect(self.root / 'business.sqlite3')
        conn.execute('INSERT INTO chat_receipts(case_id, phase, state, due, attempts) VALUES(?, ?, ?, ?, ?)',
                     (cid, phase, state, due, attempts))
        conn.commit()
        conn.close()

    def test_03_supervise_force_kills_hung_process_and_escalates_to_t3(self):
        comp_state = {}
        restarts = {'bridge_daemon': None}
        snap = {'bridge_daemon': {'health': 'dead_or_stale'}}
        t0 = 1795260000.0
        fake_proc = MagicMock()
        fake_proc.poll.return_value = 0

        restart_calls = []
        heal_calls = []

        def fake_restart(root, comp, *, force_kill=False, log_path=None):
            restart_calls.append((comp, force_kill))
            return fake_proc, ([9999] if force_kill else [])

        def fake_heal(root, comp, reason, details, snapshot, on_done):
            heal_calls.append((comp, reason, details))
            on_done({'triggered': True, 'thread_id': 'heal-thread-1'})

        with patch.object(watchdog, 'pid_alive', return_value=True), \
             patch.object(watchdog, '_restart_component', side_effect=fake_restart), \
             patch.object(watchdog, '_async_t3_heal', side_effect=fake_heal):
            # At t0+10s: live PID stale, waits before force kill
            watchdog._supervise_component(self.root, 'bridge_daemon', comp_state, 'dead_or_stale', 9999, t0, restarts, snap)
            watchdog._supervise_component(self.root, 'bridge_daemon', comp_state, 'dead_or_stale', 9999, t0 + 10, restarts, snap)
            self.assertEqual(restart_calls, [])
            self.assertIn('waiting_before_force_kill', comp_state.get('recovery_blocker', ''))

            # At t0+50s (> 45s): force kills and restarts attempt #1
            watchdog._supervise_component(self.root, 'bridge_daemon', comp_state, 'dead_or_stale', 9999, t0 + 50, restarts, snap)
            self.assertEqual(restart_calls, [('bridge_daemon', True)])
            self.assertEqual(comp_state['attempts'], 1)
            self.assertEqual(heal_calls, [])

            # At t0+80s (after retry_at): force kills and restarts attempt #2 -> escalates to T3
            watchdog._supervise_component(self.root, 'bridge_daemon', comp_state, 'dead_or_stale', 9999, t0 + 80, restarts, snap)
            self.assertEqual(len(restart_calls), 2)
            self.assertEqual(comp_state['attempts'], 2)
            self.assertEqual(len(heal_calls), 1)
            self.assertEqual(heal_calls[0][0], 'bridge_daemon')
            self.assertTrue(comp_state['t3_heal_triggered'])

    def test_04_t3_self_heal_guardrails(self):
        now = 1795260000.0
        launched = []

        def fake_start(root, project_id, provider, model, title, prompt, *, wait=False, timeout=60, options=None):
            launched.append({'project_id': project_id, 'provider': provider, 'model': model,
                             'title': title, 'wait': wait, 'options': options})
            return {'exit_code': 0, 'thread_id': f'tid-{len(launched)}'}

        ok_server = lambda root: {'ok': True, 'reason': 'ready'}
        down_server = lambda root: {'ok': False, 'reason': 'server_pid_dead'}

        # 1. Server down -> skipped cleanly
        r0 = t3_self_heal.maybe_trigger(self.root, 'bridge_daemon', 'dead_or_stale', now=now, start_thread_fn=fake_start, server_status_fn=down_server)
        self.assertFalse(r0['triggered'])
        self.assertEqual(r0['status'], 't3_server_unavailable')

        # 2. First trigger succeeds non-blocking (wait=False)
        r1 = t3_self_heal.maybe_trigger(self.root, 'bridge_daemon', 'dead_or_stale', now=now, start_thread_fn=fake_start, server_status_fn=ok_server)
        self.assertTrue(r1['triggered'])
        self.assertEqual(r1['thread_id'], 'tid-1')
        self.assertFalse(launched[0]['wait'])
        expected = dict(provider='antigravity', model='gemini-4-neon', effort='high', options={'thought_level': 'high'})
        self.assertEqual(launched[0]['options'], expected['options'])
        self.assertEqual({key: r1[key] for key in expected}, expected)
        history = json.loads((self.root / t3_self_heal.STATE_FILE).read_text(encoding='utf-8'))['history']
        self.assertEqual({key: history[-1][key] for key in expected}, expected)

        # 3. Within global cooldown (600s) -> blocked even for another component
        r2 = t3_self_heal.maybe_trigger(self.root, 'private_bot', 'disconnected', now=now + 120, start_thread_fn=fake_start, server_status_fn=ok_server)
        self.assertFalse(r2['triggered'])
        self.assertEqual(r2['status'], 'global_cooldown')

        # 4. After global cooldown (700s), same signature still in 1800s signature cooldown
        r3 = t3_self_heal.maybe_trigger(self.root, 'bridge_daemon', 'dead_or_stale', now=now + 700, start_thread_fn=fake_start, server_status_fn=ok_server)
        self.assertFalse(r3['triggered'])
        self.assertEqual(r3['status'], 'signature_cooldown')

        # 5. Different signature after global cooldown, but previous heal thread still running -> blocked
        r4 = t3_self_heal.maybe_trigger(
            self.root, 'private_bot', 'disconnected', now=now + 700,
            start_thread_fn=fake_start, server_status_fn=ok_server,
            is_thread_running_fn=lambda root, tid: True,
        )
        self.assertFalse(r4['triggered'])
        self.assertEqual(r4['status'], 'active_heal_thread_running')

        # 6. Once previous heal thread completed -> different signature allowed
        r5 = t3_self_heal.maybe_trigger(
            self.root, 'private_bot', 'disconnected', now=now + 700,
            start_thread_fn=fake_start, server_status_fn=ok_server,
            is_thread_running_fn=lambda root, tid: False,
        )
        self.assertTrue(r5['triggered'])
        self.assertEqual(r5['thread_id'], 'tid-2')

    def test_05_restricted_job_delegates_instead_of_spawning_doomed_child(self):
        with patch.dict(os.environ, {'FEIYU_INDEPENDENT_HOST': ''}, clear=False), \
             patch.object(win_runtime.subprocess, 'Popen', side_effect=PermissionError('Access denied')), \
             patch.object(win_runtime, 'in_kill_on_close_job', return_value=True), \
             patch.object(win_runtime, 'delegate_host_start', return_value='tray_event') as mock_del:
            mode, via = win_runtime.spawn_detached_or_delegate(
                ['python.exe', 'bridge_daemon.py', 'run'],
                cwd=self.root,
                root=self.root,
                service_name='bridge_daemon',
            )
            self.assertEqual(mode, 'delegated')
            self.assertEqual(via, 'tray_event')
            mock_del.assert_called_once()

        with patch.dict(os.environ, {'FEIYU_INDEPENDENT_HOST': ''}, clear=False), \
             patch.object(win_runtime.subprocess, 'Popen', side_effect=PermissionError('Access denied')), \
             patch.object(win_runtime, 'in_kill_on_close_job', return_value=True), \
             patch.object(win_runtime, 'delegate_host_start', return_value=None):
            mode, via = win_runtime.spawn_detached_or_delegate(
                ['python.exe', 'bridge_daemon.py', 'run'],
                cwd=self.root,
                root=self.root,
                service_name='bridge_daemon',
            )
            self.assertEqual(mode, 'blocked')
            self.assertEqual(via, 'restricted_job_no_host')

        fake_proc = MagicMock()
        with patch.dict(os.environ, {'FEIYU_INDEPENDENT_HOST': '1'}, clear=False), \
             patch.object(win_runtime.subprocess, 'Popen', side_effect=[PermissionError('Access denied'), fake_proc]) as mock_popen:
            mode, proc = win_runtime.spawn_detached_or_delegate(
                ['python.exe', 'bridge_daemon.py', 'run'],
                cwd=self.root,
                root=self.root,
                service_name='bridge_daemon',
            )
            self.assertEqual(mode, 'spawned')
            self.assertIs(proc, fake_proc)
            self.assertEqual(mock_popen.call_count, 2)

    def test_06_force_kill_never_collateral_kills_sibling_or_active_worker_by_ppid(self):
        fake_procs = [
            {'pid': 1001, 'ppid': 500, 'name': 'python.exe', 'cmdline': f'python.exe "{self.root}\\bridge_daemon.py" run'},
            {'pid': 1002, 'ppid': 1001, 'name': 'python.exe', 'cmdline': f'python.exe "{self.root}\\t3_dispatch.py" job --msgid w_1'},
            {'pid': 1003, 'ppid': 1001, 'name': 'python.exe', 'cmdline': f'python.exe "{self.root}\\private_bot_control.py" worker'},
            {'pid': 1004, 'ppid': 1001, 'name': 'python.exe', 'cmdline': f'python.exe "{self.root}\\watchdog.py" run'},
        ]
        terminated = []

        def fake_kill(pid, exit_code=1):
            terminated.append(pid)
            return True

        with patch.object(win_runtime, 'list_bridge_processes', return_value=fake_procs), \
             patch.object(win_runtime, 'pid_alive', side_effect=lambda p: p not in terminated), \
             patch.object(win_runtime, '_terminate_pid_nt', side_effect=fake_kill):
            killed = win_runtime.terminate_matching_processes(self.root, ['bridge_daemon.py'])
            self.assertEqual(killed, [1001])
            self.assertEqual(terminated, [1001])

    def test_07_post_restart_verify_clears_sibling_backoff_for_immediate_reconnect(self):
        now = 1795260500.0
        comps = {
            'bridge_daemon': {'attempts': 1, 'retry_at': now + 30},
            'private_bot': {'attempts': 2, 'retry_at': now + 120},
            'feiyu_receiver': {'attempts': 0, 'retry_at': 0},
        }
        snapshot = {
            'bridge_daemon': {'health': 'healthy', 'pid': 2001},
            'private_bot': {'health': 'disconnected', 'pid': 2002, 'configured': True},
            'feiyu_receiver': {'health': 'healthy', 'pid': 2003},
        }
        res = watchdog._post_restart_verify(self.root, 'bridge_daemon', comps, snapshot, now)
        self.assertTrue(res['verified_ok'])
        self.assertEqual(len(res['sibling_issues']), 1)
        self.assertEqual(res['sibling_issues'][0]['component'], 'private_bot')
        # Sibling backoff cleared immediately so private_bot reconnects on the very next tick
        self.assertEqual(comps['private_bot']['retry_at'], 0)

    def test_08_daemon_startup_verify_reconnects_disconnected_siblings(self):
        import bridge_daemon
        reconnected_cmds = []

        def fake_run(cmd, **kwargs):
            reconnected_cmds.append(cmd)
            return MagicMock(returncode=0)

        with patch.object(bridge_daemon.t3_dispatch, 'reconcile') as mock_rec, \
             patch('bridge_control.live', side_effect=[False, True]), \
             patch('private_bot_control.is_configured', return_value=True), \
             patch('private_bot_control.status', side_effect=[{'authenticated': False}, {'authenticated': True}]), \
             patch.object(bridge_daemon, '_read_json', return_value={'state': 'authenticated'}), \
             patch.object(bridge_daemon, 'SingleInstance') as mock_si, \
             patch.object(bridge_daemon.subprocess, 'run', side_effect=fake_run):
            mock_si.return_value.__enter__.return_value.acquired = False  # watchdog already running
            rep = bridge_daemon._startup_verify_and_reconnect(self.root)
            mock_rec.assert_called_once()
            self.assertTrue(rep['t3_reconciled'])
            self.assertEqual(rep['checks']['feiyu_receiver'], 'reconnected')
            self.assertEqual(rep['checks']['private_bot'], 'reconnected')
            self.assertEqual(rep['checks']['watchdog'], 'ok')
            self.assertEqual(sorted(rep['reconnected']), ['feiyu_receiver', 'private_bot'])
            self.assertEqual(len(reconnected_cmds), 2)

    def test_09_read_json_retry_survives_windows_replace_lock(self):
        p = self.root / 'status.json'
        p.write_text(json.dumps({'state': 'running', 'ok': True}), encoding='utf-8')
        real_read = Path.read_text
        calls = {'n': 0}

        def flaky_read(self_path, *args, **kwargs):
            if self_path == p:
                calls['n'] += 1
                if calls['n'] <= 2:
                    raise PermissionError(13, 'Access is denied')
            return real_read(self_path, *args, **kwargs)

        with patch.object(Path, 'read_text', flaky_read), patch.object(win_runtime.time, 'sleep') as mock_sleep:
            data = win_runtime.read_json_retry(p)
            self.assertEqual(data, {'state': 'running', 'ok': True})
            self.assertEqual(calls['n'], 3)
            self.assertEqual(mock_sleep.call_count, 2)

        # Genuinely missing file must return immediately with zero sleeps
        with patch.object(win_runtime.time, 'sleep') as mock_sleep:
            missing = win_runtime.read_json_retry(self.root / 'does-not-exist.json')
            self.assertEqual(missing, {})
            mock_sleep.assert_not_called()

    def test_10_health_guard_ignores_transient_post_check_blip_without_false_escalation(self):
        import health_guard
        # Step 4 passes (True), step 6 first probe fails transiently (False), second probe succeeds (True)
        daemon_seq = iter([True, False, True])
        with patch.object(health_guard, '_ensure_tray', return_value={'service': 'WecomBridge.exe', 'action': 'healthy'}), \
             patch.object(health_guard, '_is_receiver_healthy', return_value=True), \
             patch.object(health_guard, '_is_watchdog_healthy', return_value=True), \
             patch.object(health_guard, '_is_daemon_healthy', side_effect=lambda root: next(daemon_seq)), \
             patch.object(health_guard, '_run_start') as mock_start, \
             patch.object(health_guard.t3_self_heal, 'maybe_trigger') as mock_heal, \
             patch.object(health_guard.time, 'sleep'):
            rep = health_guard.run_once(self.root)
            self.assertEqual(rep['still_bad'], [])
            self.assertIsNone(rep['self_heal'])
            mock_start.assert_not_called()
            mock_heal.assert_not_called()

    def test_11_health_guard_attempts_recovery_before_escalating_post_check_drop(self):
        import health_guard
        # Healthy on initial check (True), then drops persistently (False x 5) so post-check must recover before escalating
        daemon_seq = iter([True, False, False, False, False, False])
        with patch.object(health_guard, '_ensure_tray', return_value={'service': 'WecomBridge.exe', 'action': 'healthy'}), \
             patch.object(health_guard, '_is_receiver_healthy', return_value=True), \
             patch.object(health_guard, '_is_watchdog_healthy', return_value=True), \
             patch.object(health_guard, '_is_daemon_healthy', side_effect=lambda root: next(daemon_seq, False)), \
             patch.object(health_guard, '_run_start', return_value={'script': 'bridge_daemon.py', 'exit': 1}) as mock_start, \
             patch.object(health_guard.t3_self_heal, 'maybe_trigger', return_value={'triggered': True, 'thread_id': 't-1'}) as mock_heal, \
             patch.object(health_guard.time, 'sleep'):
            rep = health_guard.run_once(self.root)
            self.assertEqual(rep['still_bad'], ['bridge_daemon'])
            mock_start.assert_called_once()
            mock_heal.assert_called_once()
            self.assertIn('diagnostics', rep)
            self.assertIn('bridge_daemon', rep['diagnostics'])

    def test_12_bridge_daemon_start_waits_for_fresh_daemon_and_dispatch_heartbeats(self):
        import bridge_daemon
        t0 = 1795261000.0
        stale_daemon = {'pid': 1111, 'state': 'running', 'updated_at': _iso(t0 - 10)}
        stale_disp = {'pid': 1111, 'state': 'running', 'updated_at': _iso(t0 - 40)}
        fresh_daemon = {'pid': 2222, 'state': 'running', 'updated_at': _iso(t0 + 0.5)}
        fresh_disp = {'pid': 2222, 'state': 'running', 'updated_at': _iso(t0 + 0.7)}
        (self.root / 'bridge-daemon-status.json').write_text(json.dumps(stale_daemon), encoding='utf-8')
        (self.root / 'local-dispatch-status.json').write_text(json.dumps(stale_disp), encoding='utf-8')

        poll_n = {'i': 0}

        def fake_sleep(_sec):
            poll_n['i'] += 1
            if poll_n['i'] == 2:
                (self.root / 'bridge-daemon-status.json').write_text(json.dumps(fresh_daemon), encoding='utf-8')
            elif poll_n['i'] == 3:
                (self.root / 'local-dispatch-status.json').write_text(json.dumps(fresh_disp), encoding='utf-8')

        is_running_seq = iter([False, True, True, True, True])
        with patch.object(bridge_daemon, 'is_running', side_effect=lambda r: next(is_running_seq, True)), \
             patch.object(bridge_daemon, '_spawn_detached', return_value=('spawned', MagicMock())), \
             patch.object(bridge_daemon.time, 'time', return_value=t0), \
             patch.object(bridge_daemon.time, 'sleep', side_effect=fake_sleep):
            res = bridge_daemon.start(self.root)
            self.assertTrue(res['running'])
            self.assertEqual(res['pid'], 2222)
            self.assertEqual(poll_n['i'], 3)

    def test_13_supervise_backoff_accounts_for_slow_force_kill_duration(self):
        comp_state = {'bad_since': 1795260000.0}
        restarts = {'bridge_daemon': None}
        snap = {'bridge_daemon': {'health': 'dead_or_stale'}}
        now = 1795260060.0
        mono_seq = iter([100.0, 115.0])  # Simulate 15s spent in slow PowerShell force-kill

        with patch.object(watchdog, 'pid_alive', return_value=True), \
             patch.object(watchdog, '_restart_component', return_value=(MagicMock(), [8888])), \
             patch.object(watchdog.time, 'monotonic', side_effect=lambda: next(mono_seq)):
            watchdog._supervise_component(self.root, 'bridge_daemon', comp_state, 'dead_or_stale', 8888, now, restarts, snap)
            # retry_at must be now + 15s elapsed + 10s backoff = now + 25s, never already expired
            self.assertGreaterEqual(comp_state['retry_at'], now + 25.0)

    def test_14_pending_expiry_sweep_skips_native_write_lock_when_no_stale_legacy_jobs(self):
        import business_queue
        import pending_expiry
        import t3_dispatch

        business_queue.initialize(self.root)
        with t3_dispatch.db(self.root) as nconn:
            nconn.execute(
                'CREATE TABLE IF NOT EXISTS jobs(msgid TEXT PRIMARY KEY, kind TEXT, state TEXT, status TEXT, updated TEXT, '
                + ', '.join(f'{k} TEXT' for k in pending_expiry.START_FIELDS)
                + ')'
            )
            nconn.commit()
        with business_queue.db(self.root, True) as c:
            c.execute("INSERT INTO cases(id,anchor,chat,sender,at,epoch,title,mode,expected,category,note,updated) VALUES('w_old','a1','c1','s1','2026-01-01T00:00:00Z',1000,'t','t3',0,'expired','',1000)")
            c.execute("INSERT INTO observations(case_id,source,at,detail) VALUES('w_old',?,1000,'{}')", (pending_expiry.AUDIT,))

        # Hold a write lock on local-tasks.sqlite3 from a separate connection; sweep must NOT block or fail
        locker = sqlite3.connect(self.root / 'local-tasks.sqlite3', timeout=1)
        try:
            locker.execute('BEGIN IMMEDIATE')
            with business_queue.db(self.root, True) as c:
                c.execute('PRAGMA busy_timeout=100')
                self.assertEqual(pending_expiry.sweep(c, self.root, now=2000.0), 0)
        finally:
            locker.rollback()
            locker.close()

    def test_15_health_guard_force_kills_daemon_when_dispatch_heartbeat_stale(self):
        import health_guard
        now = time.time()
        # bridge-daemon-status.json is fresh (2s), but local-dispatch-status.json is stale (95s)
        (self.root / 'bridge-daemon-status.json').write_text(
            json.dumps({'pid': 42424, 'state': 'running', 'updated_at': _iso(now - 2)}), encoding='utf-8',
        )
        (self.root / 'local-dispatch-status.json').write_text(
            json.dumps({'pid': 42424, 'state': 'running', 'updated_at': _iso(now - 95)}), encoding='utf-8',
        )
        killed_calls = []

        def fake_kill(root, markers, **kwargs):
            killed_calls.append(list(markers))
            return [42424]

        def fake_start(py, root, script, **kwargs):
            if script == 'bridge_daemon.py':
                fresh = _iso(time.time())
                (self.root / 'bridge-daemon-status.json').write_text(
                    json.dumps({'pid': 52525, 'state': 'running', 'updated_at': fresh}), encoding='utf-8',
                )
                (self.root / 'local-dispatch-status.json').write_text(
                    json.dumps({'pid': 52525, 'state': 'running', 'updated_at': fresh}), encoding='utf-8',
                )
            return {'script': script, 'exit': 0, 'stdout': '{"running": true}'}

        with patch.object(health_guard, '_ensure_tray', return_value={'service': 'WecomBridge.exe', 'action': 'healthy'}), \
             patch.object(health_guard, '_is_receiver_healthy', return_value=True), \
             patch.object(health_guard, '_is_watchdog_healthy', return_value=True), \
             patch.object(health_guard, 'pid_alive', return_value=True), \
             patch.object(health_guard, 'terminate_matching_processes', side_effect=fake_kill), \
             patch.object(health_guard, '_run_start', side_effect=fake_start), \
             patch.object(health_guard.t3_self_heal, 'maybe_trigger') as mock_heal, \
             patch.object(health_guard.time, 'sleep'):
            rep = health_guard.run_once(self.root)
            self.assertEqual(killed_calls, [['bridge_daemon.py']])
            self.assertEqual(rep['still_bad'], [])
            mock_heal.assert_not_called()

    def test_16_t3_dispatch_serve_keeps_heartbeat_alive_while_auto_archive_blocks(self):
        import threading
        import t3_dispatch

        stop = threading.Event()
        archive_started = threading.Event()
        release_archive = threading.Event()
        heartbeats = []

        def blocking_archive(_root):
            archive_started.set()
            release_archive.wait(5.0)
            return {'triage_archived': [], 'archived': [], 'postponed': []}

        orig_atomic = t3_dispatch._atomic

        def track_atomic(path, text):
            if Path(path).name == 'local-dispatch-status.json':
                heartbeats.append(time.monotonic())
                if len(heartbeats) >= 3 and archive_started.is_set():
                    stop.set()
                    release_archive.set()
            return orig_atomic(path, text)

        class FastSignal:
            def __init__(self, _root):
                pass
            def wait(self, _seconds):
                time.sleep(0.02)
                return False
            def close(self):
                pass

        with patch.object(t3_dispatch, 'T3Signal', FastSignal), \
             patch.object(t3_dispatch, 'sweep_auto_archive', side_effect=blocking_archive), \
             patch.object(t3_dispatch.quota_relay, 'sweep_all_t3_threads'), \
             patch.object(t3_dispatch, 'reconcile'), \
             patch.object(t3_dispatch, 'tick', return_value=False), \
             patch.object(t3_dispatch.t3_client, 'server_status', return_value={'ok': True, 'reason': 'ready', 'port': 3773}), \
             patch.object(t3_dispatch, '_atomic', side_effect=track_atomic):
            t3_dispatch.serve(stop, self.root)

        self.assertTrue(archive_started.is_set())
        self.assertGreaterEqual(len(heartbeats), 3)

    def test_17_concurrent_maybe_trigger_launches_only_one_heal_thread(self):
        import threading

        entered_launcher = threading.Event()
        release_launcher = threading.Event()
        launch_calls = []

        def slow_launcher(root, project_id, provider, model, title, prompt, **kwargs):
            launch_calls.append(title)
            entered_launcher.set()
            release_launcher.wait(5.0)
            return {'exit_code': 0, 'thread_id': 'mcp:heal-concurrent-1'}

        results = {}

        def call_trigger(comp):
            results[comp] = t3_self_heal.maybe_trigger(
                self.root,
                comp,
                'dead_or_stale',
                now=1796094289.0,
                start_thread_fn=slow_launcher,
                server_status_fn=lambda _r: {'ok': True, 'reason': 'ready'},
                is_thread_running_fn=lambda _r, _tid: False,
            )

        t1 = threading.Thread(target=call_trigger, args=('feiyu_receiver',))
        t1.start()
        self.assertTrue(entered_launcher.wait(3.0))

        t2 = threading.Thread(target=call_trigger, args=('bridge_daemon',))
        t2.start()
        t2.join(timeout=3.0)
        self.assertFalse(t2.is_alive())
        self.assertEqual(results['bridge_daemon']['triggered'], False)
        self.assertEqual(results['bridge_daemon']['status'], 'concurrent_trigger_in_progress')

        release_launcher.set()
        t1.join(timeout=3.0)
        self.assertFalse(t1.is_alive())
        self.assertEqual(results['feiyu_receiver']['triggered'], True)
        self.assertEqual(results['feiyu_receiver']['status'], 'triggered')
        self.assertEqual(len(launch_calls), 1)

        saved = json.loads((self.root / t3_self_heal.STATE_FILE).read_text(encoding='utf-8'))
        self.assertEqual(saved['daily_count'], 1)
        self.assertEqual(saved['active_thread_id'], 'mcp:heal-concurrent-1')
        self.assertEqual(len(saved['history']), 1)


if __name__ == '__main__':
    unittest.main()
