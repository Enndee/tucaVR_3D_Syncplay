import json
import subprocess
import unittest

from quest_autojoin_setup import (
    PACKAGE,
    VERSION_CODE,
    VERSION_NAME,
    command,
    marker_preflight_script,
    publish_script,
    setup,
    select_preloaded,
)

H1_HARDWARE_SERIAL = '2G0YC1ZF7V00FX'
PACKAGE_INFO = f'versionCode={VERSION_CODE} minSdk=26 targetSdk=34\nversionName={VERSION_NAME}\n'.encode()


class AutoJoinSetupTests(unittest.TestCase):
    def test_selects_exact_unambiguous_preload_paused(self):
        class Client:
            released = False
            def release_control(self):
                self.released = True
            def request(self, path, body=None):
                if path == '/api/v1/library':
                    return {'entries': [dict(name='VR_Movies', type='directory', id='a' * 64)]}
                if path.startswith('/api/v1/library/'):
                    return {'entries': [dict(name='movie.mp4', type='file', id='b' * 64)]}
                if body is None:
                    return dict(revision=4, audio_enabled=False)
                self.body = body
                return dict(media_id=body['media_id'], playing=body['playing'])
        client = Client()
        observer = type('Observer', (), {'join': lambda self, name: client})()
        self.assertEqual(select_preloaded(observer, 'VR_Movies', 'movie.mp4'), 'b' * 64)
        self.assertEqual(client.body['expected_revision'], 4)
        self.assertFalse(client.body['playing'])
        self.assertTrue(client.body['preload_required'])
        self.assertTrue(client.released)

    def test_failed_selection_releases_control(self):
        class Client:
            released = False
            def request(self, path, body=None):
                return {'entries': []}
            def release_control(self):
                self.released = True
        client = Client()
        observer = type('Observer', (), {'join': lambda self, name: client})()
        with self.assertRaisesRegex(Exception, 'missing or ambiguous'):
            select_preloaded(observer, 'missing', 'movie.mp4')
        self.assertTrue(client.released)

    def test_cleanup_failure_does_not_mask_selection_failure(self):
        class Client:
            def request(self, path, body=None):
                return {'entries': []}
            def release_control(self):
                raise OSError('connection lost')
        observer = type('Observer', (), {'join': lambda self, name: Client()})()
        with self.assertRaisesRegex(Exception, 'shared folder is missing or ambiguous') as caught:
            select_preloaded(observer, 'missing', 'movie.mp4')
        self.assertTrue(any('credential release failed' in note for note in caught.exception.__notes__))

    def test_command_requires_exact_media_id_and_http_origin(self):
        data = json.loads(command('http://192.168.1.2:18775', 'ab' * 32))
        self.assertEqual(data['mode'], 'preloaded')
        self.assertTrue(data['allow_http'])
        for origin in ('https://host', 'http://user@host', 'http://host/path', 'http://host/?x=1'):
            with self.assertRaises(ValueError):
                command(origin, 'ab' * 32)
        with self.assertRaises(ValueError):
            command('http://host', '../movie')

    def test_setup_targets_one_device_and_publishes_before_launch(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append((args, kwargs))
            output = (b'device\n' if args[-1] == 'get-state' else
                      H1_HARDWARE_SERIAL.encode() + b'\n' if args[-1] == 'ro.serialno' else
                      PACKAGE_INFO if args[-3:] == ['dumpsys', 'package', PACKAGE] else b'')
            return subprocess.CompletedProcess(args, 0, output, b'')
        setup('adb', '192.168.1.3:5555', 'http://192.168.1.2:18775', 'ab' * 32,
              expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertTrue(all(args[1:3] == ['-s', '192.168.1.3:5555'] for args, _ in calls))
        self.assertIn(['adb', '-s', '192.168.1.3:5555', 'shell', 'getprop', 'ro.serialno'],
                      [args for args, _ in calls])
        self.assertEqual(PACKAGE, 'com.tucavr.q1beta')
        self.assertIn(['adb', '-s', '192.168.1.3:5555', 'shell', 'run-as', PACKAGE, 'id'],
                      [args for args, _ in calls])
        stop = next(args for args, _ in calls if 'force-stop' in args)
        self.assertEqual(stop[-1], PACKAGE)
        publish = next((args, kwargs) for args, kwargs in calls if 'cat > files/shared_autojoin.tmp' in args[-1])
        self.assertIn('shared_autojoin.tmp', publish[0][-1])
        self.assertEqual(json.loads(publish[1]['input'])['media_id'], 'ab' * 32)
        launch = next(args for args, _ in calls if 'monkey' in args)
        self.assertEqual(launch[launch.index('-p') + 1], PACKAGE)
        self.assertLess(calls.index(publish), calls.index(next(x for x in calls if 'monkey' in x[0])))

    def test_publication_is_no_clobber_and_preconditions_guard_the_write(self):
        preflight = marker_preflight_script()
        self.assertIn('test ! -e files/shared_autojoin.json &&', preflight)
        self.assertIn('test ! -e files/shared_autojoin.json.claimed &&', preflight)
        self.assertTrue(preflight.endswith('test ! -e files/shared_autojoin.tmp'))
        script = publish_script()
        self.assertIn('test ! -e files/shared_autojoin.json &&', script)
        self.assertIn('test ! -e files/shared_autojoin.json.claimed &&', script)
        self.assertIn('test ! -e files/shared_autojoin.tmp && set -C &&', script)
        self.assertIn('cat > files/shared_autojoin.tmp && mv -n -T files/shared_autojoin.tmp files/shared_autojoin.json', script)
        self.assertIn('&& test ! -e files/shared_autojoin.tmp', script)
        self.assertNotIn('; cat >', script)
        self.assertNotIn(' ln ', script)

    def test_failed_publish_does_not_launch(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            if args[-1] == 'get-state':
                return subprocess.CompletedProcess(args, 0, b'device\n', b'')
            if args[-1] == 'ro.serialno':
                return subprocess.CompletedProcess(args, 0, H1_HARDWARE_SERIAL.encode() + b'\n', b'')
            if args[-3:] == ['dumpsys', 'package', PACKAGE]:
                return subprocess.CompletedProcess(args, 0, PACKAGE_INFO, b'')
            failed_publish = 'run-as' in args and 'cat > files/shared_autojoin.tmp' in args[-1]
            return subprocess.CompletedProcess(args, 1 if failed_publish else 0, b'', b'')
        with self.assertRaises(RuntimeError):
            setup('adb', 'device', 'http://host', 'ab' * 32,
                  expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertFalse(any('monkey' in args for args in calls))

    def test_existing_marker_fails_before_force_stop(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            if args[-1] == 'get-state':
                return subprocess.CompletedProcess(args, 0, b'device\n', b'')
            if args[-1] == 'ro.serialno':
                return subprocess.CompletedProcess(args, 0, H1_HARDWARE_SERIAL.encode() + b'\n', b'')
            if args[-3:] == ['dumpsys', 'package', PACKAGE]:
                return subprocess.CompletedProcess(args, 0, PACKAGE_INFO, b'')
            existing_marker = args[-1] == "'" + marker_preflight_script() + "'"
            return subprocess.CompletedProcess(args, 1 if existing_marker else 0, b'', b'')
        with self.assertRaisesRegex(RuntimeError, 'ADB command failed'):
            setup('adb', 'device', 'http://host', 'ab' * 32,
                  expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertFalse(any('force-stop' in args for args in calls))
        self.assertFalse(any('cat > files/shared_autojoin.tmp' in str(args) for args in calls))

    def test_non_debuggable_current_package_fails_before_force_stop(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            failed_run_as = args[-2:] == [PACKAGE, 'id']
            output = (b'device\n' if args[-1] == 'get-state' else
                      H1_HARDWARE_SERIAL.encode() + b'\n' if args[-1] == 'ro.serialno' else
                      PACKAGE_INFO if args[-3:] == ['dumpsys', 'package', PACKAGE] else b'')
            return subprocess.CompletedProcess(args, 1 if failed_run_as else 0, output, b'')
        with self.assertRaisesRegex(RuntimeError, 'ADB command failed'):
            setup('adb', 'device', 'http://host', 'ab' * 32,
                  expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertFalse(any('force-stop' in args for args in calls))

    def test_candidate_version_mismatch_fails_before_run_as_or_force_stop(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            if args[-1] == 'get-state':
                output = b'device\n'
            elif args[-1] == 'ro.serialno':
                output = H1_HARDWARE_SERIAL.encode() + b'\n'
            elif args[-3:] == ['dumpsys', 'package', PACKAGE]:
                output = b'versionCode=615\nversionName=0.6.5-q1beta\n'
            else:
                output = b''
            return subprocess.CompletedProcess(args, 0, output, b'')
        with self.assertRaisesRegex(RuntimeError, 'version mismatch'):
            setup('adb', 'device', 'http://host', 'ab' * 32,
                  expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertFalse(any('run-as' in args or 'force-stop' in args for args in calls))

    def test_hardware_serial_mismatch_fails_before_package_or_force_stop(self):
        calls = []
        def invoke(args, **kwargs):
            calls.append(args)
            output = b'device\n' if args[-1] == 'get-state' else b'OTHER-HEADSET\n'
            return subprocess.CompletedProcess(args, 0, output, b'')
        with self.assertRaisesRegex(RuntimeError, 'hardware identity mismatch'):
            setup('adb', 'device', 'http://host', 'ab' * 32,
                  expected_hardware_serial=H1_HARDWARE_SERIAL, invoke=invoke)
        self.assertFalse(any('run-as' in args or 'force-stop' in args for args in calls))


if __name__ == '__main__':
    unittest.main()
