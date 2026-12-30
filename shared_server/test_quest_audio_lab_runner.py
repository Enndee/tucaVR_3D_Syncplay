import subprocess
import io
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from quest_audio_lab_runner import AdbReverse, Diagnostics, LabError, QuestClient, probe_media, run_lab


class ProbeTests(unittest.TestCase):
    def test_single_supported_stream_and_rejections(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'movie.mkv'
            path.touch()
            good = b'{"streams":[{"codec_name":"ac3","sample_rate":"48000","channels":6,"channel_layout":"5.1(side)"}]}'
            invoke = Mock(return_value=subprocess.CompletedProcess([], 0, good))
            self.assertEqual(probe_media(path, executable='python', invoke=invoke), str(path))
            for payload in (b'{"streams":[]}', good.replace(b'5.1(side)', b'stereo'), b'bad'):
                invoke.return_value = subprocess.CompletedProcess([], 0, payload)
                with self.assertRaises(LabError):
                    probe_media(path, executable='python', invoke=invoke)
            multi = good.replace(b']}', b', {"codec_name":"aac","sample_rate":"48000","channels":2,"channel_layout":"stereo"}]}')
            invoke.return_value = subprocess.CompletedProcess([], 0, multi)
            with self.assertRaises(LabError):
                probe_media(path, executable='python', invoke=invoke)
            self.assertEqual(probe_media(path, executable='python', invoke=invoke, first_audio=True), str(path))
            invoke.return_value = subprocess.CompletedProcess([], 0, multi.replace(b'"ac3"', b'"aac"', 1))
            with self.assertRaises(LabError):
                probe_media(path, executable='python', invoke=invoke, first_audio=True)


class ReverseTests(unittest.TestCase):
    def test_allocate_and_remove_only_matching_mapping(self):
        invoke = Mock(side_effect=[subprocess.CompletedProcess([], 0, b'32123\n'),
                                   subprocess.CompletedProcess([], 0, b'usb tcp:32123 tcp:12345\n'),
                                   subprocess.CompletedProcess([], 0, b'')])
        reverse = AdbReverse('adb', 'quest', 12345, invoke=invoke)
        self.assertEqual(reverse.open(), 32123)
        reverse.close()
        self.assertIn('--no-rebind', invoke.call_args_list[0].args[0])
        self.assertEqual(invoke.call_args_list[-1].args[0][-2:], ['--remove', 'tcp:32123'])

    def test_changed_mapping_is_not_removed(self):
        invoke = Mock(side_effect=[subprocess.CompletedProcess([], 0, b'32123'),
                                   subprocess.CompletedProcess([], 0, b'usb tcp:32123 tcp:54321')])
        reverse = AdbReverse('adb', 'quest', 12345, invoke=invoke)
        reverse.open()
        with self.assertRaises(LabError):
            reverse.close()
        self.assertEqual(invoke.call_count, 2)

    def test_invalid_allocation_never_guesses_ownership(self):
        invoke = Mock(return_value=subprocess.CompletedProcess([], 0, b''))
        reverse = AdbReverse('adb', 'quest', 12345, invoke=invoke)
        with self.assertRaises(LabError):
            reverse.open()
        reverse.close()
        self.assertEqual(invoke.call_count, 1)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        events = self.events

        class Capture:
            def summary(self):
                return {'packets': 1, 'bytes': 128}

        class Lab:
            def __init__(self, *args, **kwargs):
                self.capture = Capture()
                self.error = None
                self.control = Mock()
                self.control.snapshot.return_value = {'owner': 'quest'}

            def start(self):
                events.append('lab-start')
                return 1, 'secret', 10000

            def acknowledge_muted(self, *args):
                events.append('muted')

            def commit(self, **kwargs):
                events.append('commit')

            def close(self):
                events.append('lab-close')

        class Reverse:
            def __init__(self, *args):
                pass

            def open(self):
                events.append('reverse-open')
                return 10001

            def close(self):
                events.append('reverse-close')

        self.lab, self.reverse = Lab, Reverse
        self.client = Mock()
        self.client.start.side_effect = lambda *args: events.append('client-start')
        self.client.wait_muted.return_value = True
        self.client.healthy.return_value = True
        self.client.stop.side_effect = lambda *args: events.append('client-stop') or True

    def run_one(self):
        return run_lab(adb='adb', serial='quest', source='s', session='x',
                       client=self.client, duration=.001, timeout=1,
                       lab_factory=self.lab, reverse_factory=self.reverse)

    def test_readiness_then_commit_and_ordered_cleanup(self):
        self.assertEqual(self.run_one()['packets'], 1)
        self.assertEqual(self.events, ['lab-start', 'reverse-open', 'client-start',
                                       'muted', 'commit', 'lab-close', 'client-stop', 'reverse-close'])

    def test_unverified_mute_never_commits(self):
        self.client.wait_muted.return_value = False
        with self.assertRaises(LabError):
            self.run_one()
        self.assertNotIn('commit', self.events)
        self.assertEqual(self.events[-3:], ['lab-close', 'client-stop', 'reverse-close'])

    def test_failed_start_still_requests_stop(self):
        self.client.start.side_effect = RuntimeError('lost reply')
        with self.assertRaises(RuntimeError):
            self.run_one()
        self.assertIn('client-stop', self.events)

    def test_stop_failure_is_not_reported_as_success(self):
        self.client.stop.side_effect = None
        self.client.stop.return_value = False
        with self.assertRaisesRegex(LabError, 'stop unconfirmed'):
            self.run_one()
        self.assertEqual(self.events[-2:], ['lab-close', 'reverse-close'])
        self.client.stop.assert_called_once()

    def test_nonfinite_duration_rejected_before_start(self):
        with self.assertRaises(ValueError):
            run_lab(adb='adb', serial='quest', source='s', session='x',
                    client=self.client, duration=float('nan'))
        self.assertEqual(self.events, [])

    def test_truncated_capture_fails_closed(self):
        base = self.lab
        class Truncated(base):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.capture.summary = lambda: {'packets': 1, 'bytes': 1, 'truncated': True}
        self.lab = Truncated
        with self.assertRaisesRegex(LabError, 'capture limit'):
            self.run_one()
        self.assertEqual(self.events[-3:], ['lab-close', 'client-stop', 'reverse-close'])

    def test_lost_mute_aborts_capture(self):
        self.client.healthy.return_value = False
        with self.assertRaisesRegex(LabError, 'route failed'):
            self.run_one()
        self.assertEqual(self.events[-3:], ['lab-close', 'client-stop', 'reverse-close'])


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = QuestClient('adb', 'serial', '/sdcard/Movies/test.mkv', 'source', 'session')

    def test_status_exact_binding_and_sequence(self):
        self.client._run = Mock(return_value=b'{"epoch":1,"session":"session","source":"source","muted":true,"sender":3,"sequence":1}')
        self.assertTrue(self.client._status(1, 'source', 'session'))
        self.assertFalse(self.client._status(2, 'source', 'session'))
        self.client.last_progress -= 3
        self.assertFalse(self.client._status(1, 'source', 'session'))
        self.client._run.return_value = b'{"epoch":1,"session":"session","source":"source","muted":true,"sender":3,"sequence":2}'
        self.assertTrue(self.client._status(1, 'source', 'session'))
        self.client._run.return_value = b'{"epoch":1,"session":"session","source":"source","muted":false,"sender":3,"sequence":3}'
        self.assertFalse(self.client._status(1, 'source', 'session'))

    def test_start_sends_secret_only_as_stdin(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, 0, b'NAME\n' if 'ps' in args else b'')
        self.client.invoke = invoke
        self.client.start(1, 'a' * 64, 1234)
        self.assertTrue(any(b'"token":"' in (kw.get('input') or b'') for _, kw in calls))
        self.assertNotIn('a' * 64, repr([args for args, _ in calls]))
        write = next((args, kw) for args, kw in calls if b'"token":"' in (kw.get('input') or b''))
        self.assertEqual(write[0][3:8], ['shell', 'run-as', 'com.tucavr', 'sh', '-c'])
        self.assertEqual(shlex.split(write[0][8]), ['umask 077; set -C; cat > files/quest_audio_lab.json'])

    def test_private_failure_checks_exit_status(self):
        self.client.invoke = Mock(return_value=subprocess.CompletedProcess([], 1, b'', b'not found'))
        with self.assertRaises(LabError):
            self.client._private('cat files/quest_audio_lab.json')
        self.assertEqual(self.client.invoke.call_args.args[0][3:8], ['shell', 'run-as', 'com.tucavr', 'sh', '-c'])

    @unittest.skipUnless(os.environ.get('QUEST_LAB_MARKER_SERIAL') and os.environ.get('QUEST_LAB_MARKER_ADB'),
                         'read-only Quest marker is opt-in')
    def test_real_device_readonly_private_marker_and_exit(self):
        client = QuestClient(os.environ['QUEST_LAB_MARKER_ADB'], os.environ['QUEST_LAB_MARKER_SERIAL'],
                             '/sdcard/test', 'source', 'session')
        self.assertEqual(client._private('printf LAB_MARKER'), b'LAB_MARKER')
        with self.assertRaises(LabError):
            client._private('exit 37')

    def test_stop_requires_absent_process_and_disconnect_fails(self):
        self.client.armed = True
        self.client._run = Mock(side_effect=[b'', LabError('disconnected')])
        with self.assertRaises(LabError):
            self.client.stop(1, 'source', 'session', .1)

    def test_redacted_independent_status_checks_and_read_failure(self):
        output = io.StringIO()
        self.client.diagnostics = Diagnostics(output)
        self.client._run = Mock(return_value=b'{"epoch":2,"session":"secret-session","source":"secret-source","muted":false,"sender":1,"sequence":3,"token":"secret-token","path":"secret-path"}')
        self.assertFalse(self.client._status(1, 'source', 'session'))
        self.client._run.side_effect = LabError('secret-error')
        self.assertFalse(self.client._status(1, 'source', 'session'))
        samples = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(samples[0]['read'], 'ok')
        for field in ('epoch_match', 'session_match', 'source_match', 'muted', 'sender_ready'):
            self.assertFalse(samples[0][field])
        self.assertTrue(samples[0]['sequence_valid'])
        self.assertEqual(samples[1]['read'], 'adb_error')
        self.assertNotIn('secret', output.getvalue())

    def test_status_shell_v2_and_sanitized_parse_errors(self):
        output = io.StringIO()
        self.client.diagnostics = Diagnostics(output)
        self.client._run = Mock(side_effect=[b'', b'cat: secret-path', b'{"secret":', b'\xff'])
        for _ in range(4):
            self.assertFalse(self.client._status(1, 'source', 'session'))
        self.client._run.assert_any_call('shell', 'run-as', 'com.tucavr', 'cat', 'files/quest_audio_lab.status')
        samples = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([s['read'] for s in samples], ['invalid_json', 'invalid_json', 'invalid_json', 'invalid_utf8'])
        self.assertEqual([s['shape'] for s in samples[:3]], ['empty', 'other', 'object'])
        self.assertNotIn('secret', output.getvalue())

    def test_remote_failure_propagates_as_adb_error(self):
        output = io.StringIO()
        self.client.diagnostics = Diagnostics(output)
        self.client.invoke = Mock(return_value=subprocess.CompletedProcess([], 1, b'', b'secret error'))
        self.assertFalse(self.client._status(1, 'source', 'session'))
        self.assertEqual(json.loads(output.getvalue())['read'], 'adb_error')
        self.assertNotIn('secret', output.getvalue())

    def test_adb_errors_are_distinguished_without_raw_stderr(self):
        output = io.StringIO()
        self.client.diagnostics = Diagnostics(output)
        self.client.invoke = Mock(side_effect=[
            subprocess.CompletedProcess([], 1, b'', b'error: device offline secret-token'),
            subprocess.CompletedProcess([], 1, b'', b'cat: secret-path: No such file or directory'),
            subprocess.TimeoutExpired('adb', 5),
            OSError('secret-path')])
        for _ in range(4):
            self.assertFalse(self.client._status(1, 'source', 'session'))
        samples = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([s['error_kind'] for s in samples], ['exit', 'exit', 'timeout', 'launch_error'])
        self.assertEqual([s['stderr_kind'] for s in samples[:2]], ['device_offline', 'not_found'])
        self.assertEqual(samples[0]['exit_code'], 1)
        self.assertNotIn('secret', output.getvalue())

    def test_trace_is_bounded(self):
        output = io.StringIO()
        diag = Diagnostics(output, limit=2)
        for _ in range(5):
            diag.emit('stage', name='waiting_mute')
        self.assertEqual(len(output.getvalue().splitlines()), 2)


if __name__ == '__main__':
    unittest.main()