import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quest_silent_session_runner import ADB, HTTP, TestError, run_test
from quest_audio_observer import observer_token_from_key


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.count = 0

    def request(self, path, body=None):
        self.calls.append((path, body))
        if path.endswith('/observe'):
            self.count += 1
            result = dict(playing=False, audio_enabled=False, preload_required=True,
                          preload_ready=True, active=False)
            if self.count > 1:
                result.update(playing=True, active=True, epoch=1, phase='playing', ready=True,
                              committed=True, packets=3, bytes=384, truncated=False)
            return result
        return dict(ready=True, committed=True, packets=3, bytes=384, truncated=False)


class FakeADB:
    def __init__(self):
        self.events = []
        self.armed = False
    def preflight(self):
        self.events.append('preflight')
    def arm(self):
        self.events.append('arm')
        self.armed = True
    def disarm(self):
        if self.armed:
            self.events.append('disarm')
            self.armed = False


class RunnerTests(unittest.TestCase):
    def test_main_reports_test_error_without_masking_it(self):
        from quest_silent_session_runner import main
        with patch('quest_silent_session_runner.shutil.which', return_value='adb'), \
             patch.dict(os.environ, {'QUEST_AUDIO_OBSERVER_TOKEN': '00' * 32}), \
             patch('quest_silent_session_runner.HTTP'), \
             patch('quest_silent_session_runner.run_test', side_effect=TestError('lease revoked before capture')), \
             patch('quest_silent_session_runner.print') as output:
            code = main(['--server', 'http://localhost', '--adb', 'adb', '--serial', 'device',
                         '--confirm-silent-trusted-lan'])
        self.assertEqual(code, 1)
        self.assertIn('lease revoked before capture', output.call_args.args[0])

    def test_main_derives_observer_token_from_explicit_config(self):
        from quest_silent_session_runner import main
        key = bytes(range(32))
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'server.json'
            config.write_text(json.dumps({'key': key.hex()}), encoding='utf-8')
            with patch('quest_silent_session_runner.shutil.which', return_value='adb'), \
                 patch.dict(os.environ, {'QUEST_AUDIO_OBSERVER_TOKEN': ''}), \
                 patch('quest_silent_session_runner.HTTP') as http, \
                 patch('quest_silent_session_runner.run_test', return_value={'packets': 1}), \
                 patch('quest_silent_session_runner.print'):
                code = main(['--server', 'http://localhost', '--adb', 'adb', '--serial', 'device',
                             '--observer-config', str(config), '--confirm-silent-trusted-lan'])
        self.assertEqual(code, 0)
        http.assert_called_once_with('http://localhost', observer_token_from_key(key))

    def test_success_uses_observed_lease_without_requesting_or_committing(self):
        http, adb = FakeHTTP(), FakeADB()
        result = run_test(http, adb)
        self.assertEqual(result['packets'], 3)
        self.assertEqual(result['minimum_packets'], 1)
        self.assertEqual(adb.events, ['preflight', 'arm', 'disarm'])
        self.assertEqual(http.calls[-1], ('/api/v1/quest-audio/observe', None))
        self.assertFalse(any('commit' in path for path, _ in http.calls))

    def test_sustained_check_waits_for_requested_packet_count_and_pauses(self):
        class Delayed(FakeHTTP):
            def request(self, path, body=None):
                value = super().request(path, body)
                if value.get('active') and self.count < 4:
                    value.update(packets=3, bytes=384)
                elif value.get('active'):
                    value.update(packets=4, bytes=512)
                return value

        http, adb = Delayed(), FakeADB()
        cleanup = []
        http.pause_local = lambda: cleanup.append('paused')
        result = run_test(http, adb, minimum_packets=4, pause_after=True,
                          sleep=lambda _: None)
        self.assertEqual(result['packets'], 4)
        self.assertEqual(result['minimum_packets'], 4)
        self.assertEqual(cleanup, ['paused'])
        self.assertEqual(adb.events, ['preflight', 'arm', 'disarm'])

    def test_rejects_active_or_audible_session_before_adb(self):
        http, adb = FakeHTTP(), FakeADB()
        http.request = lambda *args: dict(playing=True, audio_enabled=True)
        with self.assertRaises(TestError):
            run_test(http, adb)
        self.assertEqual(adb.events, [])

    def test_requires_explicit_silent_server_capability(self):
        http, adb = FakeHTTP(), FakeADB()
        http.request = lambda *args: dict(playing=False, audio_enabled=False, preload_required=True,
                                         preload_ready=True)
        with self.assertRaises(TestError):
            run_test(http, adb)
        self.assertEqual(adb.events, [])

    def test_lease_loss_is_failure(self):
        class Lost(FakeHTTP):
            def request(self, path, body=None):
                value = super().request(path, body)
                if value.get('active'):
                    value.update(packets=0, bytes=0)
                if self.count > 2:
                    value['active'] = False
                return value
        adb = FakeADB()
        with self.assertRaisesRegex(TestError, 'revoked.*last phase: playing'):
            run_test(Lost(), adb, sleep=lambda _: None)
        self.assertEqual(adb.events, ['preflight', 'arm', 'disarm'])

    def test_preflight_failure_does_not_arm_or_disarm(self):
        class OfflineADB(FakeADB):
            def preflight(self):
                self.events.append('preflight')
                raise TestError('ADB device is not online')
        adb = OfflineADB()
        with self.assertRaisesRegex(TestError, 'not online'):
            run_test(FakeHTTP(), adb)
        self.assertEqual(adb.events, ['preflight'])

    def test_arm_failure_does_not_attempt_cleanup(self):
        class ArmFailure(FakeADB):
            def arm(self):
                self.events.append('arm')
                raise TestError('marker already exists')
        adb = ArmFailure()
        with self.assertRaisesRegex(TestError, 'already exists'):
            run_test(FakeHTTP(), adb)
        self.assertEqual(adb.events, ['preflight', 'arm'])

    def test_pc_audio_change_or_missing_state_invalidates_capture(self):
        for value in (True, None):
            class AudioChanged(FakeHTTP):
                def request(self, path, body=None):
                    state = super().request(path, body)
                    if self.count > 1:
                        state['audio_enabled'] = value
                    return state
            with self.subTest(audio_enabled=value):
                with self.assertRaisesRegex(TestError, 'PC audio enabled or unknown'):
                    run_test(AudioChanged(), FakeADB(), sleep=lambda _: None)

    def test_adb_uses_explicit_serial_stdin_and_no_install_or_launch(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append((args, kwargs))
            output = b'device\n' if args[-1] == 'get-state' else b'123\n'
            return subprocess.CompletedProcess(args, 0, output, b'')
        adb = ADB('adb', 'serial:123', invoke)
        adb.preflight()
        adb.arm()
        self.assertTrue(all(call[0][1:3] == ['-s', 'serial:123'] for call in calls))
        self.assertTrue(json.loads(calls[-1][1]['input'])['silent_sink_only'])
        self.assertNotIn('install', str(calls))
        self.assertNotIn('am start', str(calls))
        self.assertIn('set -C', calls[-1][0][-1])
        self.assertEqual(ADB.PACKAGE, 'com.tucavr.q1beta')
        adb.disarm()
        self.assertIn('rm -f -- files/quest_audio_shared_silent.optin', calls[-1][0][-1])
        count = len(calls)
        adb.disarm()
        self.assertEqual(len(calls), count)

    def test_adb_accepts_explicit_legacy_package_and_rejects_malformed_package(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            output = b'device\n' if args[-1] == 'get-state' else b'123\n'
            return subprocess.CompletedProcess(args, 0, output, b'')
        adb = ADB('adb', 'serial', invoke, package='com.tucavr')
        adb.preflight()
        self.assertIn(['adb', '-s', 'serial', 'shell', 'pidof', 'com.tucavr'], calls)
        with self.assertRaisesRegex(ValueError, 'package name'):
            ADB('adb', 'serial', invoke, package='../com.tucavr')

    def test_cli_passes_package_sustained_threshold_and_cleanup(self):
        from quest_silent_session_runner import main
        with patch('quest_silent_session_runner.shutil.which', return_value='adb'), \
             patch('quest_silent_session_runner.HTTP'), \
             patch('quest_silent_session_runner.ADB') as adb_type, \
             patch('quest_silent_session_runner.run_test', return_value={'packets': 512}) as run, \
             patch('quest_silent_session_runner.print'):
            code = main(['--server', 'http://localhost', '--adb', 'adb', '--serial', 'device',
                         '--package', 'com.example.q1beta', '--minimum-packets', '768',
                         '--pause-after', '--confirm-silent-trusted-lan'])
        self.assertEqual(code, 0)
        self.assertEqual(adb_type.call_args.kwargs['package'], 'com.example.q1beta')
        self.assertEqual(run.call_args.kwargs['minimum_packets'], 768)
        self.assertTrue(run.call_args.kwargs['pause_after'])

    def test_disarm_never_removes_marker_not_created_by_runner(self):
        calls = []
        adb = ADB('adb', 'serial', lambda args, **kwargs: calls.append(args))
        adb.disarm()
        self.assertEqual(calls, [])

    def test_origin_and_credentials_rejected(self):
        for origin, token in [('https://example', 'x'), ('http://user@host', 'x'), ('http://host/path', 'x'), ('http://host', 'x\ny')]:
            with self.assertRaises(ValueError):
                HTTP(origin, token)


if __name__ == '__main__':
    unittest.main()
