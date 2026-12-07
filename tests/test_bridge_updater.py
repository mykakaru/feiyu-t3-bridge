"""Offline unit tests for bridge_updater.py and update settings persistence."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import bridge_updater
import settings


def _make_release_zip(dest: Path, files: dict[str, str | bytes], root_prefix: str = 'mykakaru-feiyu-t3-bridge-abc123') -> Path:
    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            data = content.encode('utf-8') if isinstance(content, str) else content
            zf.writestr(f'{root_prefix}/{rel}', data)
    return dest


class TestBridgeUpdater(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / 'version.json').write_text(
            json.dumps(
                {
                    'version': '1.1.0',
                    'tag': 'v1.1.0',
                    'released_at': '2026-12-05',
                    'repo': 'mykakaru/feiyu-t3-bridge',
                    'title': 'v1.1.0',
                    'notes': 'Initial auto-update release',
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
        (self.root / 't3-bridge-config.json').write_text(
            json.dumps(
                {
                    'version': 2,
                    'enabled': True,
                    'engine': 't3',
                    't3_project_id': 'mcp:test-project',
                    'update_check_enabled': True,
                    'update_check_interval_days': 3,
                    'update_repo': 'mykakaru/feiyu-t3-bridge',
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
        (self.root / 'bridge_daemon.py').write_text('# old daemon\n', encoding='utf-8', newline='\n')
        (self.root / 'panel_backend.py').write_text('# old panel\n', encoding='utf-8', newline='\n')
        (self.root / 'unchanged.py').write_text('# same\n', encoding='utf-8', newline='\n')
        (self.root / 'identity_mapping.json').write_text('{"owner_ws_userids":["U_FIXTURE_0001"]}', encoding='utf-8')
        (self.root / 'receiver-credentials.dpapi').write_bytes(b'secret-dpapi-bytes')
        (self.root / 'business.sqlite3').write_bytes(b'sqlite-db-bytes')
        (self.root / 'queue').mkdir()
        (self.root / 'queue' / 'm1.json').write_text('{"msgid":"m1"}', encoding='utf-8')

    def tearDown(self):
        self._tmp.cleanup()

    def test_bad_bundle_never_writes_target(self):
        import os
        for filename, body in [('broken.py','if :'),('broken.cjs','let x = ;'),('WecomBridge.cs','class {')]:
            if filename.endswith('.cs') and (os.name != 'nt' or not bridge_updater.find_csc_exe()):
                continue
            with self.subTest(file=filename), tempfile.TemporaryDirectory() as temp:
                release = Path(temp)/'release.zip'
                _make_release_zip(release,{'bridge/version.json':'{"version":"1.2.0"}',
                    'bridge/bridge_daemon.py':'# proposed', 'bridge/panel_backend.py':'# proposed',
                    'bridge/'+filename:body})
                before={p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                result=bridge_updater.apply_update(self.root,local_zip_path=release,restart_services=False)
                self.assertFalse(result['ok'])
                self.assertFalse(result['updated'])
                self.assertTrue(result['error'])
                self.assertEqual(before,{p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_phone_update_preflight_error_and_reload_pid(self):
        import os
        import time
        from unittest.mock import patch
        import focus_chat, bridge_daemon
        from identity import CLI_OWNER
        snap={'update_available':True,'last_check_ok':True,'latest_version':'1.2.0','current_version':'1.1.0',
              'latest_notes':'测试','latest_zipball_url':'https://example.invalid/release'}
        path=self.root/'post-update-notice.json'
        with patch.object(bridge_updater,'check_for_updates',return_value=snap), patch.object(focus_chat,'send_markdown_chunked') as send:
            with patch('interactive_cards.offer') as offer:
                focus_chat._handle_update_command(self.root,{'owner_chat':CLI_OWNER,'arg':'check'})
                self.assertEqual(offer.call_args.args[1],'bridge_update')
            def fail(*args,**kwargs):
                self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['old_daemon_pid'],os.getpid())
                return {'ok':False,'error':'broken.cjs'}
            with patch.object(bridge_updater,'apply_update',side_effect=fail):
                _, apply=focus_chat._handle_update_command(self.root,{'owner_chat':CLI_OWNER,'arg':'apply'})
                apply()
                self.assertFalse(path.exists())
                self.assertIn('broken.cjs',send.call_args.args[-1])
        notice=dict(owner_chat=CLI_OWNER,bot_channel='private_bot',created_at=time.time(),
                    old_daemon_pid=os.getpid(),to_version=bridge_updater.read_local_version(self.root)['version'])
        bridge_updater._atomic_write_json(path,notice)
        with patch('private_bot_control.status',return_value={'authenticated':True}),patch('bridge_control.live',return_value=True),patch('private_bot_control.send_markdown',return_value={'success':True,'errcode':0}) as push:
            self.assertFalse(bridge_daemon.flush_post_update_notice(self.root))
            push.assert_not_called()
            bridge_updater._atomic_write_json(self.root/'status.json',{'state':'authenticated'})
            bridge_updater._atomic_write_json(path,dict(notice,old_daemon_pid=os.getpid()+1))
            self.assertTrue(bridge_daemon.flush_post_update_notice(self.root))
            self.assertFalse(path.exists())
            push.assert_called_once()

    def test_version_comparison(self):
        self.assertEqual(bridge_updater.compare_versions('v1.1.0', '1.1.0'), 0)
        self.assertFalse(bridge_updater.is_newer_version('v1.1.0', '1.1.0'))
        self.assertTrue(bridge_updater.is_newer_version('v1.2.0', '1.1.0'))
        self.assertTrue(bridge_updater.is_newer_version('1.1.1', '1.1.0'))
        self.assertTrue(bridge_updater.is_newer_version('1.1.0', '1.1.0-beta.1'))
        self.assertFalse(bridge_updater.is_newer_version('1.0.9', '1.1.0'))

    def test_interval_schedule_and_github_release_check(self):
        t0 = datetime(2026, 12, 5, 8, 0, 0, tzinfo=timezone.utc)
        calls = []

        def fake_get(url, headers, timeout):
            calls.append(url)
            if url.endswith('/releases/latest'):
                body = {
                    'tag_name': 'v1.2.0',
                    'name': 'v1.2.0 Release',
                    'body': '## 更新内容\n- 新增特性 A',
                    'published_at': '2026-12-08T02:00:00Z',
                    'html_url': 'https://github.com/mykakaru/feiyu-t3-bridge/releases/tag/v1.2.0',
                    'zipball_url': 'https://api.github.com/repos/mykakaru/feiyu-t3-bridge/zipball/v1.2.0',
                    'draft': False,
                }
                return 200, json.dumps(body).encode('utf-8')
            return 404, b''

        # First check is due -> fetches online and triggers prompt
        res1 = bridge_updater.check_for_updates(self.root, force=False, http_get=fake_get, now_epoch=t0.timestamp())
        self.assertTrue(res1['checked_online'])
        self.assertTrue(res1['update_available'])
        self.assertTrue(res1['should_prompt'])
        self.assertEqual(res1['latest_version'], '1.2.0')
        self.assertEqual(len(calls), 1)

        # 1 day later (< 3 days) -> does not hit network
        t1 = t0 + timedelta(days=1)
        res2 = bridge_updater.check_for_updates(self.root, force=False, http_get=fake_get, now_epoch=t1.timestamp())
        self.assertFalse(res2['checked_online'])
        self.assertEqual(len(calls), 1)

        # 3 days later -> due again
        t3 = t0 + timedelta(days=3, minutes=5)
        res3 = bridge_updater.check_for_updates(self.root, force=False, http_get=fake_get, now_epoch=t3.timestamp())
        self.assertTrue(res3['checked_online'])
        self.assertEqual(len(calls), 2)

    def test_manifest_fallback_when_no_github_release(self):
        def fake_get(url, headers, timeout):
            if url.endswith('/releases/latest'):
                return 404, b'{"message":"Not Found"}'
            if url.endswith('/bridge/version.json'):
                return 200, json.dumps({
                    'version': '1.3.0',
                    'tag': 'v1.3.0',
                    'released_at': '2026-12-10',
                    'highlights': ['清单兜底更新'],
                }).encode('utf-8')
            return 404, b''

        res = bridge_updater.check_for_updates(self.root, force=True, http_get=fake_get)
        self.assertEqual(res['last_source'], 'repo_manifest')
        self.assertEqual(res['latest_version'], '1.3.0')
        self.assertIn('清单兜底更新', res['latest_notes'])
        self.assertTrue(res['should_prompt'])

    def test_skip_and_remind_later_and_manual_override(self):
        t0 = datetime(2026, 12, 5, 8, 0, 0, tzinfo=timezone.utc)

        def fake_get(url, headers, timeout):
            return 200, json.dumps({
                'tag_name': 'v1.2.0',
                'body': 'Release notes',
                'published_at': '2026-12-05T08:00:00Z',
                'html_url': 'https://github.com/mykakaru/feiyu-t3-bridge/releases/tag/v1.2.0',
                'zipball_url': 'https://api.github.com/repos/mykakaru/feiyu-t3-bridge/zipball/v1.2.0',
            }).encode('utf-8')

        bridge_updater.check_for_updates(self.root, force=True, http_get=fake_get, now_epoch=t0.timestamp())

        # Remind later 24h -> suppressed at +6h, prompts again at +25h
        bridge_updater.remind_later(self.root, hours=24, now_epoch=t0.timestamp())
        s_6h = bridge_updater.get_update_snapshot(self.root, now_epoch=(t0 + timedelta(hours=6)).timestamp())
        self.assertFalse(s_6h['should_prompt'])
        s_25h = bridge_updater.get_update_snapshot(self.root, now_epoch=(t0 + timedelta(hours=25)).timestamp())
        self.assertTrue(s_25h['should_prompt'])

        # Skip v1.2.0 -> suppressed automatically, still shown on explicit force=True
        bridge_updater.skip_version(self.root, 'v1.2.0')
        s_skip = bridge_updater.get_update_snapshot(self.root, now_epoch=(t0 + timedelta(hours=30)).timestamp())
        self.assertFalse(s_skip['should_prompt'])
        self.assertEqual(s_skip['skipped_version'], '1.2.0')
        s_force = bridge_updater.check_for_updates(self.root, force=True, http_get=fake_get, now_epoch=(t0 + timedelta(hours=30)).timestamp())
        self.assertTrue(s_force['should_prompt'])

    def test_settings_persistence(self):
        bridge_updater.save_update_config(self.root, 7)
        prefs = settings.read(self.root)
        self.assertEqual(prefs['update_check_interval_days'], 7)
        self.assertTrue(prefs['update_check_enabled'])

        bridge_updater.save_update_config(self.root, 0)
        prefs2 = settings.read(self.root)
        self.assertEqual(prefs2['update_check_interval_days'], 0)
        self.assertFalse(prefs2['update_check_enabled'])
        self.assertFalse(bridge_updater.is_check_due(self.root))

    def test_url_allowlist_and_protected_file_filters(self):
        self.assertTrue(bridge_updater.is_allowed_update_url('https://api.github.com/repos/mykakaru/feiyu-t3-bridge/zipball/v1.2.0'))
        self.assertTrue(bridge_updater.is_allowed_update_url('https://github.com/mykakaru/feiyu-t3-bridge/archive/refs/heads/main.zip'))
        self.assertFalse(bridge_updater.is_allowed_update_url('http://github.com/mykakaru/feiyu-t3-bridge/archive/main.zip'))
        self.assertFalse(bridge_updater.is_allowed_update_url('https://evil.example/mykakaru/feiyu-t3-bridge/zipball/v1.2.0'))
        self.assertFalse(bridge_updater.is_allowed_update_url('https://api.github.com/repos/other/repo/zipball/v1.2.0'))

        self.assertTrue(bridge_updater.is_safe_source_relpath('bridge_daemon.py'))
        self.assertTrue(bridge_updater.is_safe_source_relpath('WecomBridge.cs'))
        self.assertTrue(bridge_updater.is_safe_source_relpath('version.json'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('t3-bridge-config.json'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('identity_mapping.json'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('receiver-credentials.dpapi'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('business.sqlite3'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('queue/a.json'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('../escape.py'))
        self.assertFalse(bridge_updater.is_safe_source_relpath('WecomBridge.exe'))

    def test_apply_update_preserves_user_data_and_creates_backup(self):
        zip_path = self.root / 'test-release.zip'
        _make_release_zip(
            zip_path,
            {
                'bridge/version.json': json.dumps({'version': '1.2.0', 'tag': 'v1.2.0', 'repo': 'mykakaru/feiyu-t3-bridge'}),
                'bridge/bridge_daemon.py': '# new daemon v1.2.0\n',
                'bridge/panel_backend.py': '# new panel v1.2.0\n',
                'bridge/unchanged.py': '# same\n',
                'bridge/new_helper.py': '# added helper\n',
                # Malicious / accidental user files in zip must be ignored!
                'bridge/t3-bridge-config.json': '{"t3_project_id":"OVERWRITTEN"}',
                'bridge/identity_mapping.json': '{"owner_ws_userids":["EVIL"]}',
                'bridge/receiver-credentials.dpapi': b'EVIL',
                'bridge/business.sqlite3': b'EVIL',
                'bridge/queue/m1.json': '{"msgid":"EVIL"}',
            },
        )

        res = bridge_updater.apply_update(
            self.root,
            local_zip_path=zip_path,
            restart_services=False,
            compile_tray=False,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['previous_version'], '1.1.0')
        self.assertEqual(res['new_version'], '1.2.0')
        self.assertIn('bridge_daemon.py', res['updated_files'])
        self.assertIn('new_helper.py', res['updated_files'])
        self.assertNotIn('unchanged.py', res['updated_files'])
        self.assertEqual(res['unchanged_count'], 1)

        # Updated source files applied
        self.assertEqual((self.root / 'bridge_daemon.py').read_text(encoding='utf-8'), '# new daemon v1.2.0\n')
        self.assertEqual((self.root / 'new_helper.py').read_text(encoding='utf-8'), '# added helper\n')

        # Backup contains old source files
        backup_dir = Path(res['backup_dir'])
        self.assertTrue(backup_dir.is_dir())
        self.assertEqual((backup_dir / 'bridge_daemon.py').read_text(encoding='utf-8'), '# old daemon\n')

        # Protected user files strictly untouched
        self.assertIn('mcp:test-project', (self.root / 't3-bridge-config.json').read_text(encoding='utf-8'))
        self.assertIn('U_FIXTURE_0001', (self.root / 'identity_mapping.json').read_text(encoding='utf-8'))
        self.assertEqual((self.root / 'receiver-credentials.dpapi').read_bytes(), b'secret-dpapi-bytes')
        self.assertEqual((self.root / 'business.sqlite3').read_bytes(), b'sqlite-db-bytes')
        self.assertEqual((self.root / 'queue' / 'm1.json').read_text(encoding='utf-8'), '{"msgid":"m1"}')

    def test_zip_slip_rejected(self):
        bad_zip = self.root / 'evil.zip'
        with zipfile.ZipFile(bad_zip, 'w') as zf:
            zf.writestr('../pwned.py', 'print("evil")')
        with self.assertRaises(ValueError):
            bridge_updater.apply_update(self.root, local_zip_path=bad_zip, restart_services=False, compile_tray=False)


if __name__ == '__main__':
    unittest.main()
