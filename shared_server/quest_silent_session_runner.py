"""Observe an already paired Quest's explicitly opted-in silent session test.

Does not launch, install, force-stop or configure the app, and never opens a
speaker. HTTP and ADB are trusted; use only an isolated network.
"""
import argparse
import http.client
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

try:
    from .quest_audio_observer import observer_token_from_config
except ImportError:
    from quest_audio_observer import observer_token_from_config


class TestError(RuntimeError):
    pass


class HTTP:
    def __init__(self, origin, token):
        url = urlsplit(origin)
        if (url.scheme != 'http' or not url.hostname or url.username or url.password or
                url.path not in ('', '/') or url.query or url.fragment):
            raise ValueError('plain HTTP origin required')
        if not token or not token.isascii() or '\r' in token or '\n' in token:
            raise ValueError('valid bearer required')
        self.host, self.port, self.token = url.hostname, url.port or 80, token

    def request(self, path, body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=2)
        headers = {'Authorization': 'Bearer ' + self.token}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        try:
            conn.request('GET' if body is None else 'POST', path, payload, headers)
            response = conn.getresponse()
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                raise TestError('HTTP request rejected or response too large')
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise TestError('invalid HTTP response')
            return value
        finally:
            conn.close()

    def join(self, name):
        """Obtain a loopback-only control token without enrolling a player."""
        if self.host not in ('127.0.0.1', 'localhost'):
            raise ValueError('local control requires loopback')
        conn = http.client.HTTPConnection(self.host, self.port, timeout=2)
        try:
            conn.request('POST', '/api/v1/local-control', '{}',
                         {'Content-Type': 'application/json'})
            response = conn.getresponse()
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                raise TestError('local control request rejected')
            value = json.loads(raw)
            token = value.get('token') if isinstance(value, dict) else None
            if not isinstance(token, str) or not token or not token.isascii():
                raise TestError('invalid join response')
            return HTTP('http://' + self.host + ':' + str(self.port), token)
        finally:
            conn.close()

    def release_control(self):
        """Release a local-control credential after the caller's work is done."""
        return self.request('/api/v1/local-control/release', {})

    def pause_local(self):
        """Pause/revoke a test lease through a loopback-only local-control token."""
        local = HTTP('http://127.0.0.1:' + str(self.port), 'local-control-bootstrap')
        control = local.join('silent-test-cleanup')
        try:
            return control.request('/api/v1/session', {'playing': False})
        finally:
            control.release_control()


class ADB:
    PACKAGE = 'com.tucavr.q1beta'
    MARKER = 'files/quest_audio_shared_silent.optin'

    def __init__(self, executable, serial, invoke=subprocess.run, *, package=None):
        if not serial or serial.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
            raise ValueError('explicit ADB serial required')
        package = self.PACKAGE if package is None else package
        if not isinstance(package, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', package):
            raise ValueError('valid Android package name required')
        self.adb, self.serial, self.invoke, self.package = executable, serial, invoke, package
        self._marker_created = False

    def run(self, *args, data=None):
        try:
            result = self.invoke([self.adb, '-s', self.serial, *args], input=data,
                                 capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TestError('ADB unavailable or timed out') from exc
        if result.returncode:
            raise TestError('ADB command failed')
        return result.stdout

    def preflight(self):
        if self.run('get-state').strip() != b'device':
            raise TestError('ADB device is not online')
        if not self.run('shell', 'pidof', self.package).strip():
            raise TestError('Quest app must already be running')
        self.run('shell', 'run-as', self.package, 'true')

    def arm(self):
        # Exclusive creation: never replace an existing marker or claimed marker.
        script = ('umask 077; test ! -e files/quest_audio_shared_silent.claimed || exit 1; '
                  'set -C; cat > files/quest_audio_shared_silent.optin')
        self.run('shell', 'run-as', self.package, 'sh', '-c', "'" + script + "'",
                 data=b'{"allow_plaintext_lan":true,"silent_sink_only":true}')
        self._marker_created = True

    def disarm(self):
        """Remove only the opt-in marker created by this runner invocation."""
        if not self._marker_created:
            return
        script = 'rm -f -- files/quest_audio_shared_silent.optin'
        self.run('shell', 'run-as', self.package, 'sh', '-c', "'" + script + "'")
        self._marker_created = False


def run_test(http, adb, *, timeout=30, interval=.2, minimum_packets=1,
             pause_after=False, clock=time.monotonic, sleep=time.sleep):
    if (not math.isfinite(timeout) or not 1 <= timeout <= 120 or not 0 < interval <= 1 or
            type(minimum_packets) is not int or not 1 <= minimum_packets <= 1000000 or
            type(pause_after) is not bool):
        raise ValueError('invalid silent test parameters')
    initial = http.request('/api/v1/quest-audio/observe')
    if (initial.get('playing') is not False or initial.get('audio_enabled') is not False or
            initial.get('preload_required') is not True or initial.get('preload_ready') is not True or
            initial.get('active') is not False):
        raise TestError('session must be paused, preloaded and ready with PC audio disabled')
    adb.preflight()
    adb.arm()
    try:
        deadline = clock() + timeout
        epoch = None
        seen_playing = False
        last_phase = None
        while clock() < deadline:
            state = http.request('/api/v1/quest-audio/observe')
            # Initial safety preconditions can change while the Quest is joining.
            # Never count packets as a valid silent test if PC audio is on or unknown.
            if state.get('audio_enabled') is not False:
                raise TestError('PC audio enabled or unknown during silent test')
            if state.get('active') is True:
                if (type(state.get('epoch')) is not int or
                        state.get('phase') not in ('prepared', 'landing', 'await_attach', 'playing')):
                    raise TestError('invalid lease status')
                if epoch is not None and epoch != state['epoch']:
                    raise TestError('lease changed during test')
                epoch = state['epoch']
                last_phase = state['phase']
                seen_playing |= state.get('playing') is True and state['phase'] == 'playing'
                status = state
                if (type(status.get('packets')) is not int or type(status.get('bytes')) is not int or
                        type(status.get('ready')) is not bool or type(status.get('committed')) is not bool or
                        type(status.get('truncated')) is not bool):
                    raise TestError('invalid capture status')
                if (seen_playing and status['committed'] and status['packets'] >= minimum_packets and
                        status['bytes'] > 0):
                    return {'playing_observed': True, 'packets': status['packets'],
                            'minimum_packets': minimum_packets, 'bytes': status['bytes'],
                            'truncated': status['truncated']}
            elif state.get('active') is not False:
                raise TestError('invalid observer status')
            elif epoch is not None:
                raise TestError('lease revoked before capture; last phase: ' + (last_phase or 'unknown'))
            sleep(interval)
        raise TestError('timed out waiting for silent capture')
    finally:
        try:
            adb.disarm()
        finally:
            if pause_after:
                http.pause_local()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True, help='isolated trusted-LAN HTTP origin')
    parser.add_argument('--adb', required=True, help='path to adb executable')
    parser.add_argument('--serial', required=True)
    parser.add_argument('--package', default=ADB.PACKAGE,
                        help='already running debug app package (default: %(default)s)')
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument('--minimum-packets', type=int, default=512,
                        help='require this many received packets before success (default: %(default)s)')
    parser.add_argument('--pause-after', action='store_true',
                        help='pause and revoke the test session using loopback local control')
    parser.add_argument('--confirm-silent-trusted-lan', action='store_true')
    parser.add_argument('--observer-config', default=None,
                        help='local shared-server config for the observer token (default: GUI config path)')
    args = parser.parse_args(argv)
    if not args.confirm_silent_trusted_lan:
        parser.error('explicit --confirm-silent-trusted-lan required')
    if not shutil.which(args.adb):
        parser.error('adb executable not found')
    try:
        token = os.environ.get('QUEST_AUDIO_OBSERVER_TOKEN')
        if not token:
            token = observer_token_from_config(args.observer_config)
        client = HTTP(args.server, token)
        result = run_test(client, ADB(args.adb, args.serial, package=args.package),
                          timeout=args.timeout, minimum_packets=args.minimum_packets,
                          pause_after=args.pause_after)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (TestError, ValueError, OSError, json.JSONDecodeError, http.client.HTTPException) as exc:
        print('Silent test failed: ' + (str(exc) if isinstance(exc, TestError) else type(exc).__name__), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
