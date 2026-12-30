"""Opt-in one-Quest AC-3 lab; captures encoded packets, never plays audio.

Requires the matching debuggable Quest build and a pre-existing identical device
file. This candidate is not yet verified on a device. ADB is a trusted channel.
"""
import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time

try:
    from .quest_audio_lab import LoopbackLab
except ImportError:
    from quest_audio_lab import LoopbackLab


class LabError(RuntimeError):
    pass


def capture_snapshot(capture):
    """Copy one bounded, coherent prefix of the silent encoded stream."""
    with capture.lock:
        data = bytes(capture.data)
        return data, dict(packets=capture.packets, bytes=len(data),
                          sha256=hashlib.sha256(data).hexdigest(),
                          truncated=capture.truncated, closed=capture.closed)


def save_capture(path, data, result):
    """Save only a complete matching snapshot to a newly created file."""
    if (not result['packets'] or not data or result['truncated'] or
            result['bytes'] != len(data) or
            result['sha256'] != hashlib.sha256(data).hexdigest()):
        raise LabError('invalid capture snapshot')
    with open(path, 'xb') as output:
        output.write(data)


class AdbError(LabError):
    def __init__(self, kind, exit_code=None, stderr_kind=None):
        super().__init__('ADB command failed')
        self.kind, self.exit_code, self.stderr_kind = kind, exit_code, stderr_kind


def classify_adb_stderr(data):
    """Return fixed categories only; never persist device output or user data."""
    text = data.lower() if isinstance(data, bytes) else b''
    if b'device offline' in text or b'device is offline' in text:
        return 'device_offline'
    if b'device not found' in text or b'no devices/emulators found' in text:
        return 'device_not_found'
    if b'unauthorized' in text:
        return 'unauthorized'
    if b'no such file or directory' in text:
        return 'not_found'
    if b'not debuggable' in text or b'unknown package' in text:
        return 'run_as_denied'
    if b'permission denied' in text:
        return 'permission_denied'
    return 'other' if text else 'empty'


PACKAGE = 'com.tucavr'


class Diagnostics:
    """Bounded JSONL trace; callers pass only fixed stage names and booleans."""
    def __init__(self, stream, limit=2048):
        self.stream, self.limit, self.count = stream, limit, 0
        self.started = time.monotonic()

    def emit(self, event, **fields):
        if self.count >= self.limit:
            return
        record = {'event': event, 'elapsed_ms': round((time.monotonic() - self.started) * 1000), **fields}
        self.stream.write(json.dumps(record, separators=(',', ':')) + '\n')
        self.stream.flush()
        self.count += 1


class QuestClient:
    """One-shot run-as control; no credentials in ADB argv or logs."""
    def __init__(self, adb, serial, device_path, source, session, *, invoke=subprocess.run, diagnostics=None):
        if not serial or serial.startswith('-'):
            raise ValueError('explicit serial required')
        if not re.fullmatch(r'/sdcard/[A-Za-z0-9_. /()\-]+', device_path) or '..' in device_path.split('/'):
            raise ValueError('device path must be a safe absolute /sdcard path')
        self.adb, self.serial, self.path = adb, serial, device_path
        self.source, self.session, self.invoke = source, session, invoke
        self.command = None
        self.armed = False
        self.last_sequence = None
        self.last_progress = None
        self.diagnostics = diagnostics

    def _emit(self, event, **fields):
        if self.diagnostics is not None:
            self.diagnostics.emit(event, **fields)

    def _run(self, *args, data=None, timeout=5):
        try:
            result = self.invoke([self.adb, '-s', self.serial, *args], input=data,
                                 capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise AdbError('timeout') from exc
        except OSError as exc:
            raise AdbError('launch_error') from exc
        if result.returncode:
            raise AdbError('exit', result.returncode, classify_adb_stderr(result.stderr))
        return result.stdout

    def _private(self, command, *, data=None, timeout=5):
        return self._run('shell', 'run-as', PACKAGE, 'sh', '-c', shlex.quote(command),
                         data=data, timeout=timeout)

    def _running(self):
        output = self._run('shell', 'ps', '-A', '-o', 'NAME').decode('utf-8', 'strict').splitlines()
        if not output or output[0].strip() != 'NAME':
            raise LabError('cannot verify package processes')
        return any(line.strip() == PACKAGE or line.strip().startswith(PACKAGE + ':') for line in output[1:])

    def verify_media(self, host_path):
        digest = hashlib.sha256()
        with open(host_path, 'rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        out = self._run('shell', 'sha256sum', shlex.quote(self.path), timeout=120)
        if not re.fullmatch(rb'[0-9a-f]{64}\s+.+\s*', out) or out[:64].decode() != digest.hexdigest():
            raise LabError('device media does not match host media')

    def start(self, epoch, token, device_port):
        if self._running():
            raise LabError('stop the Quest app before starting the lab')
        self._private('rm -f files/quest_audio_lab.status files/quest_audio_lab.status.tmp')
        command = dict(path=self.path, address=f'127.0.0.1:{device_port}', token=token,
                       epoch=epoch, session=self.session, source=self.source,
                       allow_plaintext_lan=True)
        self.command = json.dumps(command, separators=(',', ':')).encode()
        # Never replace an unconsumed command. The token is sent only on stdin.
        self.armed = True
        self._private('umask 077; set -C; cat > files/quest_audio_lab.json', data=self.command)
        self._run('shell', 'am', 'start', '-n', PACKAGE + '/.VRActivity',
                  '--es', 'video_path', shlex.quote(self.path), timeout=10)

    def _status(self, epoch, source, session):
        try:
            # shell-v2 propagates the remote exit code and separates stderr;
            # exec-out can report success while returning an error as stdout.
            raw = self._run('shell', 'run-as', PACKAGE, 'cat', 'files/quest_audio_lab.status')
            if len(raw) > 4096:
                self._emit('status', read='oversize')
                return False
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                self._emit('status', read='invalid_utf8', bytes=len(raw))
                return False
            try:
                status = json.loads(text)
            except json.JSONDecodeError as exc:
                stripped = text.lstrip()
                shape = ('empty' if not stripped else 'object' if stripped.startswith('{') else
                         'array' if stripped.startswith('[') else 'other')
                self._emit('status', read='invalid_json', bytes=len(raw), shape=shape,
                           error_position=exc.pos)
                return False
            if not isinstance(status, dict):
                self._emit('status', read='invalid_json_type')
                return False
            sequence = status.get('sequence')
            valid_sequence = type(sequence) is int and 1 <= sequence <= 9223372036854775807
            checks = dict(epoch_match=type(status.get('epoch')) is int and status['epoch'] == epoch,
                          source_match=status.get('source') == source,
                          session_match=status.get('session') == session,
                          muted=status.get('muted') is True,
                          sender_ready=type(status.get('sender')) is int and status['sender'] == 3,
                          sequence_valid=valid_sequence)
            if not all(checks.values()):
                self._emit('status', read='ok', **checks, sequence_state='invalid_or_unchecked')
                return False
            if self.last_sequence is not None and sequence < self.last_sequence:
                self._emit('status', read='ok', **checks, sequence_state='regressed')
                return False
            changed = sequence != self.last_sequence
            if sequence != self.last_sequence:
                self.last_sequence, self.last_progress = sequence, time.monotonic()
            fresh = self.last_progress is not None and time.monotonic() - self.last_progress < 2
            self._emit('status', read='ok', **checks,
                       sequence_state='advanced' if changed else ('unchanged' if fresh else 'stale'))
            return fresh
        except AdbError as exc:
            self._emit('status', read='adb_error', error_kind=exc.kind,
                       exit_code=exc.exit_code, stderr_kind=exc.stderr_kind)
            return False
        except LabError:
            self._emit('status', read='adb_error')
            return False
        except (ValueError, TypeError, UnicodeError, AttributeError):
            self._emit('status', read='invalid_response')
            return False

    def wait_muted(self, epoch, source, session, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._status(epoch, source, session):
                return True
            time.sleep(.1)
        return False

    def healthy(self, epoch, source, session):
        return self._status(epoch, source, session)

    def stop(self, epoch, source, session, timeout):
        if not self.armed:
            return True
        self._run('shell', 'am', 'force-stop', PACKAGE)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._running():
                # Remove only an exact command we wrote, never a replacement.
                if self.command is not None:
                    try:
                        existing = self._private('cat files/quest_audio_lab.json')
                    except LabError:
                        existing = None
                    if existing == self.command:
                        self._private('rm -f files/quest_audio_lab.json')
                return True
            time.sleep(.1)
        return False


def probe_media(path, *, executable='ffprobe', invoke=subprocess.run, first_audio=False):
    """Reject ambiguous or unsupported input before starting any device operation.

    This checks container metadata only; the receiver validates every syncframe.
    By default require a single stream; first_audio explicitly selects ordinal zero,
    matching the current debug player's initial stream selection.
    """
    path = os.path.abspath(os.fspath(path))
    if not os.path.isfile(path):
        raise LabError('media file does not exist')
    if not shutil.which(executable):
        raise LabError('ffprobe not found')
    try:
        result = invoke([executable, '-v', 'error', '-select_streams', 'a',
                         '-show_entries', 'stream=codec_name,sample_rate,channels,channel_layout',
                         '-of', 'json', path], capture_output=True, timeout=15, check=False)
        if result.returncode or len(result.stdout) > 65536:
            raise LabError('ffprobe failed')
        streams = json.loads(result.stdout)['streams']
        if not isinstance(streams, list) or not streams or (not first_audio and len(streams) != 1):
            raise LabError('exactly one audio stream required')
        stream = streams[0]
        if (stream.get('codec_name'), str(stream.get('sample_rate')), stream.get('channels'),
                stream.get('channel_layout')) != ('ac3', '48000', 6, '5.1(side)'):
            raise LabError('media must contain AC-3 48 kHz 5.1(side)')
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        raise LabError('invalid or timed out ffprobe response') from exc
    return path


class AdbReverse:
    """Allocate a device port atomically and remove only our unchanged mapping."""
    def __init__(self, adb, serial, host_port, *, invoke=subprocess.run):
        if not serial or serial.startswith('-') or not 1 <= host_port <= 65535:
            raise ValueError('explicit serial and valid host port required')
        self.adb, self.serial, self.host_port, self.invoke = adb, serial, host_port, invoke
        self.device_port = None

    def _run(self, *args):
        result = self.invoke([self.adb, '-s', self.serial, *args], capture_output=True,
                             timeout=5, check=False)
        if result.returncode:
            raise LabError('ADB command failed')
        return result.stdout.decode('utf-8', 'strict').strip()

    def open(self):
        if self.device_port is not None:
            raise LabError('mapping already open')
        # tcp:0 asks adbd to allocate a free port; --no-rebind forbids replacement.
        out = self._run('reverse', '--no-rebind', 'tcp:0', f'tcp:{self.host_port}')
        if not re.fullmatch(r'[0-9]{1,5}', out) or not 1 <= int(out) <= 65535:
            raise LabError('ADB did not report an allocated port; inspect reverse mappings manually')
        self.device_port = int(out)
        return self.device_port

    def close(self):
        if self.device_port is None:
            return
        local, remote = f'tcp:{self.device_port}', f'tcp:{self.host_port}'
        rows = [line.split() for line in self._run('reverse', '--list').splitlines()]
        matches = [row for row in rows if len(row) == 3 and row[1] == local]
        if not matches:
            self.device_port = None
            return
        if len(matches) != 1 or matches[0][2] != remote:
            raise LabError('reverse mapping changed; preserved for manual inspection')
        self._run('reverse', '--remove', local)
        self.device_port = None


def run_lab(*, adb, serial, source, session, client, duration=5, timeout=10,
            capture_limit=1024 * 1024, lab_factory=LoopbackLab,
            reverse_factory=AdbReverse, diagnostics=None, capture_path=None):
    """Run one bounded attempt using a *trusted*, independently reviewed adapter.

    client.start(epoch, token, device_port) delivers credentials privately.
    client.wait_muted(epoch, source, session, timeout) must return literal True
    only for fresh, authenticated, exact-binding callback mute evidence, not a
    request acceptance. client.stop(epoch, source, session, timeout) must confirm
    sender stopped before the client can release its mute. Adapter owns selected
    media validation and must not play anything until its mute gate is active.
    Caller must use an isolated PC process and independently disable other audio.
    """
    if not (math.isfinite(duration) and math.isfinite(timeout) and
            0 < duration <= 60 and 0 < timeout <= 30):
        raise ValueError('duration/timeout out of bounds')
    if not serial or not source or not session:
        raise ValueError('explicit serial, source and session required')
    lab = lab_factory(source, session, enabled=True, timeout=timeout, capture_limit=capture_limit)
    reverse = None
    started = False
    cleanup_errors = []
    def stage(name):
        if diagnostics is not None:
            diagnostics.emit('stage', name=name)
    try:
        stage('receiver_start')
        epoch, token, port = lab.start()
        reverse = reverse_factory(adb, serial, port)
        device_port = reverse.open()
        stage('reverse_ready')
        # A failed start may nevertheless have reached the device.
        started = True
        client.start(epoch, token, device_port)
        stage('client_started')
        stage('waiting_mute')
        if client.wait_muted(epoch, source, session, timeout) is not True:
            stage('mute_not_verified')
            raise LabError('client mute readiness not verified')
        stage('mute_verified')
        lab.acknowledge_muted(epoch, source, session)
        lab.commit(timeout=timeout)
        stage('receiver_committed')
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            if (lab.error or lab.control.snapshot()['owner'] != 'quest' or
                    client.healthy(epoch, source, session) is not True):
                raise LabError('route failed during capture')
            time.sleep(min(.1, max(0, deadline - time.monotonic())))
        if capture_path is None:
            result = lab.capture.summary()
        else:
            # Snapshot and metadata must describe the same prefix while the
            # receiver is active. Subsequent packets are deliberately excluded.
            captured, result = capture_snapshot(lab.capture)
        if not result['packets'] or not result['bytes']:
            raise LabError('no committed audio captured')
        if result.get('truncated'):
            raise LabError('capture limit exceeded')
        stage('capture_complete')
    finally:
        stage('receiver_closing')
        try:
            lab.close()
            stage('receiver_closed')
        except Exception:
            stage('receiver_close_failed')
            cleanup_errors.append('receiver stop unconfirmed')
        if started:
            try:
                if client.stop(epoch, source, session, timeout) is not True:
                    raise LabError('client stop not acknowledged')
                stage('client_stopped')
            except Exception:
                stage('client_stop_failed')
                cleanup_errors.append('client stop unconfirmed; inspect device')
        if reverse is not None:
            try:
                reverse.close()
                stage('reverse_closed')
            except Exception:
                stage('reverse_close_failed')
                cleanup_errors.append('reverse cleanup unconfirmed')
        if cleanup_errors:
            raise LabError('; '.join(cleanup_errors))

    if capture_path is not None:
        # Exclusive creation, only after all owned resources stopped cleanly.
        # Never overwrite another capture or existing media.
        save_capture(capture_path, captured, result)
        result['saved'] = True
    return result


def main(argv=None, *, lab_factory=LoopbackLab):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', default='adb')
    parser.add_argument('--serial', required=True, help='one explicit ADB device serial')
    parser.add_argument('--media', required=True, help='local file to probe and hash')
    parser.add_argument('--device-path', required=True, help='identical existing /sdcard file')
    parser.add_argument('--duration', type=float, default=5)
    parser.add_argument('--timeout', type=float, default=10)
    parser.add_argument('--first-audio', action='store_true',
                        help='allow multiple audio tracks; validate first track selected by debug player')
    parser.add_argument('--confirm-stop-app', action='store_true',
                        help='acknowledge that the debug app will be started and force-stopped')
    parser.add_argument('--diagnostics', required=True,
                        help='new JSONL file for bounded, redacted stage and status evidence')
    parser.add_argument('--save-ac3', help='optional new file for encoded AC-3; no playback')
    args = parser.parse_args(argv)
    if not args.confirm_stop_app:
        parser.error('--confirm-stop-app is required')
    if not math.isfinite(args.duration) or not 0 < args.duration <= 20:
        parser.error('duration must be between 0 and 20 seconds')
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 20:
        parser.error('timeout must be between 0 and 20 seconds')
    if not shutil.which(args.adb):
        parser.error('adb not found')
    if args.save_ac3 and os.path.lexists(args.save_ac3):
        parser.error('--save-ac3 must not already exist')
    try:
        with open(args.diagnostics, 'x', encoding='utf-8', newline='\n') as trace:
            diag = Diagnostics(trace)
            try:
                diag.emit('stage', name='media_probe')
                media = probe_media(args.media, first_audio=args.first_audio)
                diag.emit('stage', name='media_probe_ok')
                source, session = secrets.token_hex(32), secrets.token_hex(32)
                client = QuestClient(args.adb, args.serial, args.device_path, source, session, diagnostics=diag)
                diag.emit('stage', name='media_hash_check')
                client.verify_media(media)
                diag.emit('stage', name='media_hash_ok')
                result = run_lab(adb=args.adb, serial=args.serial, source=source, session=session,
                                 client=client, duration=args.duration, timeout=args.timeout, diagnostics=diag,
                                 capture_path=args.save_ac3, lab_factory=lab_factory)
                diag.emit('stage', name='success')
                print(json.dumps(result, sort_keys=True))
                return 0
            except (LabError, OSError, ValueError):
                diag.emit('stage', name='failed')
                raise
    except (LabError, OSError, ValueError) as exc:
        # OSError/ValueError may contain a private path or third-party data.
        detail = str(exc) if isinstance(exc, LabError) else type(exc).__name__
        print('Lab failed:', detail, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())